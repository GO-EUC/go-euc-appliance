#!/usr/bin/env bash

set -eEuo pipefail

MARKER_FILE="/var/lib/go-euc/.installed"
CONFIG_FILE="/etc/go-euc/config.env"
BREAK_GLASS_ENV_FILE="/etc/go-euc/break-glass.env"
DASHBOARD_URL_CONFIG_FILE="/etc/go-euc/dashboard-url"
INSTALLER="/opt/go-euc-installer/scripts/step1_install_base.sh"
LOCAL_DASHBOARD_ZIP="/opt/go-euc-installer/Dashboards.zip"
LOG_FILE="/var/log/go-euc-install.log"
INSTALL_ROOT="/opt/influx-grafana"
APPLIANCE_CREDS_FILE="${INSTALL_ROOT}/appliance-login.env"
SUMMARY_FILE="${INSTALL_ROOT}/install-summary.txt"
LOGIN_BANNER_FILE="/etc/issue"
BOOTSTRAP_NETPLAN_FILE="/etc/netplan/01-go-euc-bootstrap-dhcp.yaml"
STATIC_NETPLAN_FILE="/etc/netplan/99-go-euc-appliance.yaml"
# DHCP on every wired interface: in the image, so a new appliance gets an address as soon as it boots.
DHCP_NETPLAN_FILE="/etc/netplan/01-go-euc-dhcp.yaml"
PUBLIC_DIR="${INSTALL_ROOT}/public"
# config.txt holds every appliance credential. nginx serves it at https://<appliance>/config.txt
# without a login, but only to clients on the appliance's local IPv4 subnet(s)
# (allow-list written by go-euc-local-access.sh); everyone else gets 403.
PUBLIC_CONFIG_FILE="${PUBLIC_DIR}/config.txt"
LOCAL_ACCESS_SCRIPT="/usr/local/bin/go-euc-local-access.sh"
# gid of the "nginx" user in the official nginx images, so the file need not be world-readable.
NGINX_CONTAINER_GID="101"
PUBLIC_INDEX_FILE="${PUBLIC_DIR}/index.html"
CONSOLE_CONFIG_MARKER="/var/lib/go-euc/console-config.done"
TELEGRAF_SOURCE_DIR="/opt/go-euc-installer/Telegraf"
TELEGRAF_PUBLIC_DIR="${PUBLIC_DIR}/telegraf"
TELEGRAF_REFRESH_SCRIPT="/usr/local/bin/go-euc-refresh-telegraf.sh"
LE_RENEW_SCRIPT="/usr/local/bin/go-euc-renew-letsencrypt.sh"
NGINX_CERT_SETUP_SCRIPT="/usr/local/bin/go-euc-nginx-cert-setup.sh"
TELEGRAF_PUBLISH_SCRIPT="/usr/local/bin/go-euc-publish-telegraf-config.sh"
NGINX_DIR="${INSTALL_ROOT}/nginx"
NGINX_CONF_DIR="${NGINX_DIR}/conf.d"
NGINX_CERT_DIR="${NGINX_DIR}/certs"
NGINX_ACME_WEBROOT="${NGINX_DIR}/acme"
NGINX_AUTH_DIR="${NGINX_DIR}/auth"
NGINX_HTPASSWD_FILE="${NGINX_AUTH_DIR}/htpasswd"

mkdir -p /var/lib/go-euc /etc/go-euc "${INSTALL_ROOT}"

if [[ -f "${MARKER_FILE}" ]]; then
  exit 0
fi

get_runtime_network_details() {
  RUNTIME_HOSTNAME="$(hostname 2>/dev/null || echo "<unknown>")"
  RUNTIME_IFACE="$(ip route 2>/dev/null | awk '/^default/ {print $5; exit}')"
  RUNTIME_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
  RUNTIME_GATEWAY="$(ip route 2>/dev/null | awk '/^default/ {print $3; exit}')"
  # The configured (upstream) DNS servers; /etc/resolv.conf only shows the local stub 127.0.0.53.
  RUNTIME_DNS="$(resolvectl dns 2>/dev/null | awk -F': ' 'NF>1 && $2 != "" {print $2}' | tr ' ' '\n' | grep -v '^$' | sort -u | paste -sd',' -)"
  [[ -n "${RUNTIME_DNS}" ]] || RUNTIME_DNS="$(awk '/^nameserver/ {print $2}' /etc/resolv.conf 2>/dev/null | paste -sd',' -)"

  # The console shows the interface's address live (agetty's \4), also when DHCP answers after this was written.
  RUNTIME_IFACE_LIVE="${RUNTIME_IFACE:-$(ip -o link show 2>/dev/null | awk -F': ' '$2 != "lo" {print $2; exit}' || true)}"
  [[ -n "${RUNTIME_IFACE}" ]] || RUNTIME_IFACE="<unknown>"
  [[ -n "${RUNTIME_IP}" ]] || RUNTIME_IP="<unknown>"
  if [[ -n "${RUNTIME_IFACE_LIVE}" ]]; then
    RUNTIME_IP_SHOWN="\\4{${RUNTIME_IFACE_LIVE}}"
  else
    RUNTIME_IP_SHOWN="${RUNTIME_IP}"
  fi
  [[ -n "${RUNTIME_GATEWAY}" ]] || RUNTIME_GATEWAY="<unknown>"
  [[ -n "${RUNTIME_DNS}" ]] || RUNTIME_DNS="<unknown>"
}

write_issue_status() {
  local status="$1"
  local detail="${2:-}"
  local access_block=""

  get_runtime_network_details

  # The goeucadmin login (web page, SSH, console). A password first boot generated is shown here, on the VM
  # console only; one set in config.env (unattended deployment) is not.
  if [[ "${APPLIANCE_LOGIN_PASSWORD_GENERATED:-}" == "true" && -n "${APPLIANCE_LOGIN_PASSWORD_RESOLVED:-}" ]]; then
    access_block="Appliance login (web page https://<ip>/, SSH and this console):
  username: ${APPLIANCE_LOGIN_USER_RESOLVED:-goeucadmin}
  password: ${APPLIANCE_LOGIN_PASSWORD_RESOLVED}"
  else
    access_block="Appliance login: ${APPLIANCE_LOGIN_USER_RESOLVED:-goeucadmin} with the password you set."
  fi
  # Who else can sign in (the console wizard used to say this).
  access_block="${access_block}
GO-EUC members (go-euc.com Google accounts) can also sign in to the web page with Google.
From outside your internal networks (a reverse proxy, the GO-EUC tunnel), only Google gets in."
  # The break-glass password is only shown while setup is running or failed. Once complete, credentials stay in
  # root-only files.
  if [[ "${status}" == "COMPLETE" ]]; then
    access_block="${access_block}

All credentials: sudo cat ${SUMMARY_FILE}"
  else
    access_block="${access_block}

If setup is running or failed, you can also log in with the break-glass account:
  username: ${BREAK_GLASS_USER_RESOLVED:-recovery}
  password: ${BREAK_GLASS_PASSWORD_RESOLVED:-<see ${BREAK_GLASS_ENV_FILE}>}"
  fi

  cat > "${LOGIN_BANNER_FILE}" <<EOF
GO-EUC APPLIANCE - ${status}

${access_block}

Deployment status:
  ${detail:-No additional details}

Current network:
  hostname: ${RUNTIME_HOSTNAME}
  interface: ${RUNTIME_IFACE}
  ip: ${RUNTIME_IP_SHOWN}
  gateway: ${RUNTIME_GATEWAY}
  dns: ${RUNTIME_DNS}

Troubleshooting (appliance status, containers, recent errors, log locations):
  sudo go-euc-status
EOF
  chmod 644 "${LOGIN_BANNER_FILE}" || true
}

on_firstboot_error() {
  local exit_code="$1"
  local last_log_line="<no log output>"
  if [[ -f "${LOG_FILE}" ]]; then
    last_log_line="$(awk 'NF{p=$0} END{print p}' "${LOG_FILE}")"
  fi
  write_issue_status "FAILED" "First-boot exited with code ${exit_code}. Last log line: ${last_log_line}"
}

trap 'on_firstboot_error "$?"' ERR

ensure_firstboot_prereqs() {
  # Some CI-built appliances avoid in-image package installs during virt-customize.
  # Install runtime prerequisites here when available.
  local need_update="false"
  local pkgs=()

  if ! command -v growpart >/dev/null 2>&1; then
    pkgs+=("cloud-guest-utils")
  fi
  if ! command -v vmtoolsd >/dev/null 2>&1; then
    pkgs+=("open-vm-tools")
  fi
  if ! command -v xfs_growfs >/dev/null 2>&1; then
    pkgs+=("xfsprogs")
  fi
  if ! command -v sshd >/dev/null 2>&1; then
    pkgs+=("openssh-server")
  fi

  if [[ "${#pkgs[@]}" -gt 0 ]]; then
    need_update="true"
  fi

  if [[ "${need_update}" == "true" ]]; then
    echo "[firstboot] Installing prerequisite packages: ${pkgs[*]}"
    apt-get update -y || true
    apt-get install -y "${pkgs[@]}" || true
  fi

  systemctl enable --now open-vm-tools >/dev/null 2>&1 || true
}

# Easy to read off the console and type: lower case without look-alikes (0/o, 1/l/i), in three groups of four
# (about 59 bits).
generate_readable_password() {
  python3 -c 'import secrets
alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
print("-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3)), end="")'
}

# Keeps one setting in config.env (shell-quoted), replacing an earlier value.
set_config_value() {
  local key="$1" value="$2" tmp=""
  mkdir -p "$(dirname "${CONFIG_FILE}")"
  touch "${CONFIG_FILE}"
  tmp="$(mktemp)"
  grep -Ev "^${key}=" "${CONFIG_FILE}" > "${tmp}" || true
  printf '%s=%q\n' "${key}" "${value}" >> "${tmp}"
  install -m 600 "${tmp}" "${CONFIG_FILE}"
  rm -f "${tmp}"
}

generate_password() {
  local length="${1:-16}"
  python3 -c 'import secrets, string, sys
alphabet = string.ascii_letters + string.digits
sys.stdout.write("".join(secrets.choice(alphabet) for _ in range(int(sys.argv[1]))))' "${length}"
}

# Read one key from the build-time break-glass file without touching current variables.
read_break_glass_value() {
  local key="$1"
  [[ -f "${BREAK_GLASS_ENV_FILE}" ]] || return 0
  (
    unset BREAK_GLASS_USER BREAK_GLASS_PASSWORD BREAK_GLASS_ROTATED
    # shellcheck source=/dev/null
    source "${BREAK_GLASS_ENV_FILE}" >/dev/null 2>&1 || true
    printf '%s' "${!key:-}"
  )
}

create_appliance_login() {
  local baked_user=""
  local baked_password=""
  local baked_rotated=""
  baked_user="$(read_break_glass_value BREAK_GLASS_USER)"
  baked_password="$(read_break_glass_value BREAK_GLASS_PASSWORD)"
  baked_rotated="$(read_break_glass_value BREAK_GLASS_ROTATED)"

  APPLIANCE_LOGIN_USER_RESOLVED="${APPLIANCE_LOGIN_USER:-goeucadmin}"
  # The goeucadmin password: from config.env (unattended deployment), otherwise generated once per VM, kept in
  # config.env (so a reboot during setup keeps it) and shown on the console banner.
  if [[ -n "${APPLIANCE_LOGIN_PASSWORD:-}" && "${APPLIANCE_LOGIN_PASSWORD}" != "goeucadmin" ]]; then
    APPLIANCE_LOGIN_PASSWORD_RESOLVED="${APPLIANCE_LOGIN_PASSWORD}"
  else
    APPLIANCE_LOGIN_PASSWORD_RESOLVED="$(generate_readable_password)"
    APPLIANCE_LOGIN_PASSWORD_GENERATED="true"
    set_config_value APPLIANCE_LOGIN_PASSWORD "${APPLIANCE_LOGIN_PASSWORD_RESOLVED}"
    set_config_value APPLIANCE_LOGIN_PASSWORD_GENERATED true
  fi
  BREAK_GLASS_USER_RESOLVED="${BREAK_GLASS_USER:-${baked_user:-recovery}}"
  if [[ -n "${BREAK_GLASS_PASSWORD:-}" ]]; then
    BREAK_GLASS_PASSWORD_RESOLVED="${BREAK_GLASS_PASSWORD}"
  elif [[ "${baked_rotated}" == "true" && -n "${baked_password}" ]]; then
    BREAK_GLASS_PASSWORD_RESOLVED="${baked_password}"
  else
    # The build-time password is shared by every VM made from the image: rotate it per VM.
    BREAK_GLASS_PASSWORD_RESOLVED="$(generate_password 16)"
  fi

  (
    umask 077
    {
      printf 'BREAK_GLASS_USER=%q\n' "${BREAK_GLASS_USER_RESOLVED}"
      printf 'BREAK_GLASS_PASSWORD=%q\n' "${BREAK_GLASS_PASSWORD_RESOLVED}"
      printf 'BREAK_GLASS_ROTATED=true\n'
    } > "${BREAK_GLASS_ENV_FILE}"
  )
  chmod 600 "${BREAK_GLASS_ENV_FILE}"

  if ! id -u "${APPLIANCE_LOGIN_USER_RESOLVED}" >/dev/null 2>&1; then
    useradd -m -s /bin/bash "${APPLIANCE_LOGIN_USER_RESOLVED}" || true
  fi

  usermod -aG sudo "${APPLIANCE_LOGIN_USER_RESOLVED}" >/dev/null 2>&1 || true
  printf '%s:%s\n' "${APPLIANCE_LOGIN_USER_RESOLVED}" "${APPLIANCE_LOGIN_PASSWORD_RESOLVED}" | chpasswd

  (
    umask 077
    {
      printf 'APPLIANCE_LOGIN_USER=%q\n' "${APPLIANCE_LOGIN_USER_RESOLVED}"
      printf 'APPLIANCE_LOGIN_PASSWORD=%q\n' "${APPLIANCE_LOGIN_PASSWORD_RESOLVED}"
      printf 'BREAK_GLASS_USER=%q\n' "${BREAK_GLASS_USER_RESOLVED}"
      printf 'BREAK_GLASS_PASSWORD=%q\n' "${BREAK_GLASS_PASSWORD_RESOLVED}"
    } > "${APPLIANCE_CREDS_FILE}"
  )
  chmod 600 "${APPLIANCE_CREDS_FILE}"

  if ! id -u "${BREAK_GLASS_USER_RESOLVED}" >/dev/null 2>&1; then
    useradd -m -s /bin/bash "${BREAK_GLASS_USER_RESOLVED}" || true
  fi
  usermod -aG sudo "${BREAK_GLASS_USER_RESOLVED}" >/dev/null 2>&1 || true
  printf '%s:%s\n' "${BREAK_GLASS_USER_RESOLVED}" "${BREAK_GLASS_PASSWORD_RESOLVED}" | chpasswd
}

# HTTP basic auth for the appliance landing page, /telegraf/ and /api/.
write_web_auth() {
  local hash=""
  mkdir -p "${NGINX_AUTH_DIR}"
  hash="$(printf '%s\n' "${APPLIANCE_LOGIN_PASSWORD_RESOLVED}" | openssl passwd -6 -stdin)"
  printf '%s:%s\n' "${APPLIANCE_LOGIN_USER_RESOLVED}" "${hash}" > "${NGINX_HTPASSWD_FILE}"
  # nginx workers (non-root inside the container) must be able to read the hash file.
  chmod 644 "${NGINX_HTPASSWD_FILE}"
  # The sign-in nginx includes (sso-http.conf, sso-server.conf): default.conf needs them (from outside, only Google).
  /usr/local/bin/go-euc-sso.py render >/dev/null || echo "[firstboot] WARN: go-euc-sso.py render failed" >&2
}

add_login_user_to_docker_group() {
  if getent group docker >/dev/null 2>&1; then
    usermod -aG docker "${APPLIANCE_LOGIN_USER_RESOLVED}" >/dev/null 2>&1 || true
  fi
}

configure_ssh_access() {
  if ! command -v sshd >/dev/null 2>&1; then
    return 0
  fi

  # Password-based SSH for break-glass and appliance users (runs once goeucadmin has a password of its own).
  # sshd uses the FIRST value it reads for each option, and the Ubuntu cloud image ships
  # /etc/ssh/sshd_config.d/60-cloudimg-settings.conf with "PasswordAuthentication no", which
  # overrides anything in sshd_config. Our own drop-in sorts first, so it takes effect.
  mkdir -p /etc/ssh/sshd_config.d
  cat > /etc/ssh/sshd_config.d/10-go-euc.conf <<'CONF'
# GO-EUC appliance: password login for goeucadmin and the break-glass account (enabled only
# after first boot has given goeucadmin a password of its own). Keys keep working as well.
PasswordAuthentication yes
KbdInteractiveAuthentication no
CONF
  chmod 644 /etc/ssh/sshd_config.d/10-go-euc.conf

  # Ensure host keys exist so sshd can start.
  mkdir -p /etc/ssh
  if ! ls /etc/ssh/ssh_host_*_key >/dev/null 2>&1; then
    ssh-keygen -A >/dev/null 2>&1 || true
  fi

  systemctl enable --now ssh >/dev/null 2>&1 || true
  systemctl restart ssh >/dev/null 2>&1 || true
}

publish_final_summary() {
  local saved_portainer_user="<unknown>"
  local saved_portainer_password="<unknown>"
  local saved_influx_user="<unknown>"
  local saved_influx_password="<unknown>"
  local saved_influx_org="<unknown>"
  local saved_influx_token="<unknown>"
  local saved_grafana_user="<unknown>"
  local saved_grafana_password="<unknown>"
  local saved_telegraf_token="<not-available: see ${LOG_FILE}>"
  local saved_proxmox_token="<not-available: see ${LOG_FILE}>"

  if [[ -f "${INSTALL_ROOT}/credentials.env" ]]; then
    # shellcheck source=/dev/null
    source "${INSTALL_ROOT}/credentials.env"
    saved_portainer_user="${SAVED_PORTAINER_ADMIN_USER:-<unknown>}"
    saved_portainer_password="${SAVED_PORTAINER_ADMIN_PASSWORD:-<unknown>}"
    saved_influx_user="${SAVED_INFLUX_ADMIN_USER:-<unknown>}"
    saved_influx_password="${SAVED_INFLUX_ADMIN_PASSWORD:-<unknown>}"
    saved_influx_org="${SAVED_INFLUX_ADMIN_ORG:-<unknown>}"
    saved_influx_token="${SAVED_INFLUX_ADMIN_TOKEN:-<unknown>}"
    saved_grafana_user="${SAVED_GRAFANA_ADMIN_USER:-<unknown>}"
    saved_grafana_password="${SAVED_GRAFANA_ADMIN_PASSWORD:-<unknown>}"
    if [[ -n "${SAVED_TELEGRAF_WRITE_TOKEN:-}" ]]; then
      saved_telegraf_token="${SAVED_TELEGRAF_WRITE_TOKEN}"
    fi
    if [[ -n "${SAVED_PROXMOX_WRITE_TOKEN:-}" ]]; then
      saved_proxmox_token="${SAVED_PROXMOX_WRITE_TOKEN}"
    fi
  fi

  local host_ip="<unknown>"
  host_ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
  if [[ -z "${host_ip}" ]]; then
    host_ip="<unknown>"
  fi
  # Web server port (go-euc-set-ports: standard 443, alternative 4443).
  local https_base="https://${host_ip}"
  if [[ "${APPLIANCE_HTTPS_PORT:-443}" != "443" ]]; then
    https_base="${https_base}:${APPLIANCE_HTTPS_PORT}"
  fi

  cat > "${SUMMARY_FILE}" <<EOF
============================================================
GO-EUC APPLIANCE SETUP COMPLETE
============================================================
Appliance Login (also the web page login for ${https_base}/)
  Username: ${APPLIANCE_LOGIN_USER_RESOLVED}
  Password: ${APPLIANCE_LOGIN_PASSWORD_RESOLVED}

Break Glass
  Username: ${BREAK_GLASS_USER_RESOLVED}
  Password: ${BREAK_GLASS_PASSWORD_RESOLVED}

Portainer
  URL:      ${https_base}/portainer/
  Username: ${saved_portainer_user}
  Password: ${saved_portainer_password}

GO-EUC Web
  URL:      ${https_base}/goeucweb/

InfluxDB
  URL:      ${https_base}/influx/  (also https://${host_ip}:8086/; API at ${https_base}/influx)
  Username: ${saved_influx_user}
  Password: ${saved_influx_password}
  Org:      ${saved_influx_org}
  Admin token: ${saved_influx_token}
  Telegraf write-only token: ${saved_telegraf_token}
  Proxmox Metric Server write-only token (Proxmox bucket): ${saved_proxmox_token}

Grafana
  URL:      ${https_base}/grafana/
  Username: ${saved_grafana_user}
  Password: ${saved_grafana_password}

Credential files
  ${APPLIANCE_CREDS_FILE}
  ${INSTALL_ROOT}/credentials.env
  ${SUMMARY_FILE}
============================================================
EOF
  chmod 600 "${SUMMARY_FILE}"

  cat "${SUMMARY_FILE}" >> "${LOG_FILE}"
  for tty_dev in /dev/tty1 /dev/console; do
    if [[ -w "${tty_dev}" ]]; then
      cat "${SUMMARY_FILE}" > "${tty_dev}" || true
    fi
  done

  # Keep runtime network details visible at the login prompt (credentials stay in root-only files).
  local net_info=""
  get_runtime_network_details
  net_info="Setup complete. Hostname=${RUNTIME_HOSTNAME}, Interface=${RUNTIME_IFACE}, IP=${RUNTIME_IP}, Gateway=${RUNTIME_GATEWAY}, DNS=${RUNTIME_DNS}"
  write_issue_status "COMPLETE" "${net_info}"

  publish_telegraf_files

  cat > "${PUBLIC_CONFIG_FILE}" <<EOF
GO-EUC APPLIANCE CONFIG
GeneratedUTC=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
ApplianceIP=${host_ip}

ServiceEndpoints
HTTPSBase=${https_base}
RelativeGrafana=/grafana/
RelativeInflux=/influx/
RelativePortainer=/portainer/
RelativeGoeucWeb=/goeucweb/
GrafanaURL=${https_base}/grafana/
InfluxURL=https://${host_ip}:8086/
InfluxApiURL=${https_base}/influx
PortainerURL=${https_base}/portainer/
GoeucWebURL=${https_base}/goeucweb/
PortainerDirectURL=https://${host_ip}:9443
HTTPPort=${APPLIANCE_HTTP_PORT:-80}
HTTPSPort=${APPLIANCE_HTTPS_PORT:-443}
PortainerPort=9443
InfluxPort=8086
GoeucWebContainerPort=80

Appliance Login
Username=${APPLIANCE_LOGIN_USER_RESOLVED}
Password=${APPLIANCE_LOGIN_PASSWORD_RESOLVED}

Break Glass
Username=${BREAK_GLASS_USER_RESOLVED}
Password=${BREAK_GLASS_PASSWORD_RESOLVED}

Portainer
Username=${saved_portainer_user}
Password=${saved_portainer_password}

InfluxDB
Username=${saved_influx_user}
Password=${saved_influx_password}
Org=${saved_influx_org}
AdminToken=${saved_influx_token}

Grafana
Username=${saved_grafana_user}
Password=${saved_grafana_password}

Telegraf
PackageFolder=${TELEGRAF_PUBLIC_DIR}
InfluxURL=${https_base}/influx
InfluxOrg=${saved_influx_org}
InfluxBucket=Performance
InfluxToken=${saved_telegraf_token}
InfluxTokenScope=write-only (Performance bucket)

ProxmoxMetricServer
Server=${host_ip}
Port=${APPLIANCE_HTTPS_PORT:-443}
Protocol=https
ApiPathPrefix=/influx
Organization=${saved_influx_org}
Bucket=Proxmox
Token=${saved_proxmox_token}
TokenScope=write-only (Proxmox bucket)
EOF
  # Contains every appliance credential: readable by root and the nginx container's workers only.
  chown "root:${NGINX_CONTAINER_GID}" "${PUBLIC_CONFIG_FILE}"
  chmod 640 "${PUBLIC_CONFIG_FILE}"
}

detect_primary_interface() {
  local iface=""
  local candidate=""
  iface="$(ip route 2>/dev/null | awk '/^default/ {print $5; exit}')"
  if [[ -n "${iface}" ]]; then
    printf '%s' "${iface}"
    return 0
  fi

  # Prefer first interface with carrier up.
  for candidate in /sys/class/net/*; do
    candidate="$(basename "${candidate}")"
    [[ "${candidate}" == "lo" ]] && continue
    if [[ -r "/sys/class/net/${candidate}/carrier" ]] && [[ "$(cat "/sys/class/net/${candidate}/carrier" 2>/dev/null)" == "1" ]]; then
      printf '%s' "${candidate}"
      return 0
    fi
  done

  iface="$(ip -o link show 2>/dev/null | awk -F': ' '$2 != "lo" {print $2; exit}')"
  printf '%s' "${iface}"
}

bootstrap_dhcp_network() {
  local iface=""
  local current_ip=""
  iface="$(detect_primary_interface)"
  current_ip="$(hostname -I 2>/dev/null | awk '{print $1}')"

  if [[ -n "${current_ip}" ]]; then
    echo "[firstboot] Bootstrap DHCP not needed; IP already present (${current_ip})."
    return 0
  fi
  # The appliance's own DHCP file already asks on every wired interface (with the MAC as client id). A second
  # definition for the same interface would win in networkd with another client id, and the next boot removes it
  # again: two different DHCP identities, so possibly two addresses.
  if [[ -f "${DHCP_NETPLAN_FILE}" ]]; then
    echo "[firstboot] No address from DHCP yet; ${DHCP_NETPLAN_FILE} keeps asking."
    return 0
  fi

  if [[ -z "${iface}" ]]; then
    echo "[firstboot] No network interface detected for bootstrap DHCP."
    return 0
  fi

  echo "[firstboot] Applying bootstrap DHCP config on interface ${iface}."
  cat > "${BOOTSTRAP_NETPLAN_FILE}" <<EOF
network:
  version: 2
  ethernets:
    ${iface}:
      dhcp4: true
      optional: true
EOF

  netplan generate || true
  netplan apply || true
  sleep 5
}

apply_hostname_config() {
  local new_name="${APPLIANCE_NAME:-${APPLIANCE_HOSTNAME:-}}" current="" mac=""
  if [[ -z "${new_name}" ]]; then
    # No name given (no wizard any more): the image's generic name becomes goeuc-<end of the MAC address>, so every
    # appliance has its own name in DHCP leases and DNS (sudo hostnamectl set-hostname changes it later).
    current="$(hostname 2>/dev/null || true)"
    case "${current}" in
      ""|ubuntu|localhost|localhost.localdomain)
        mac="$(cat "/sys/class/net/$(detect_primary_interface)/address" 2>/dev/null | tr -d ':' || true)"
        [[ -n "${mac}" ]] && new_name="goeuc-${mac: -6}" || new_name="goeuc-appliance"
        set_config_value APPLIANCE_NAME "${new_name}"
        ;;
    esac
  fi
  if [[ -n "${new_name}" ]]; then
    hostnamectl set-hostname "${new_name}" || true
  fi
}

# Same file as build-appliance.sh bakes into the image and go-euc-change-ip writes for "dhcp".
write_dhcp_netplan() {
  cat > "${DHCP_NETPLAN_FILE}" <<'EOF'
# GO-EUC appliance: DHCP on the wired interfaces (go-euc-change-ip <ip/prefix> switches to a static address).
network:
  version: 2
  ethernets:
    go-euc-en:
      match: {name: "en*"}
      dhcp4: true
      dhcp-identifier: mac
      optional: true
    go-euc-eth:
      match: {name: "eth*"}
      dhcp4: true
      dhcp-identifier: mac
      optional: true
EOF
  chmod 600 "${DHCP_NETPLAN_FILE}"
}

wait_for_address() {  # wait_for_address <seconds>: until an interface has a global IPv4 address
  local i
  for ((i = 0; i < $1; i += 2)); do
    [[ -n "$(ip -4 -o addr show scope global 2>/dev/null | awk '$2 != "docker0" && $2 !~ /^(br-|veth)/')" ]] && return 0
    sleep 2
  done
  return 1
}

apply_network_config() {
  local mode="${APPLIANCE_NET_MODE:-}"
  local static_ip="${APPLIANCE_STATIC_IP_CIDR:-}"
  local netmask="${APPLIANCE_NETMASK:-}"
  local gateway="${APPLIANCE_GATEWAY:-}"
  local dns_csv="${APPLIANCE_DNS:-}"
  local iface="${APPLIANCE_NET_IFACE:-$(detect_primary_interface)}"
  local dns_yaml=""
  local prefix=""

  # DHCP unless a static address was chosen (an older config.env has no APPLIANCE_NET_MODE).
  if [[ -z "${mode}" ]]; then
    [[ -n "${static_ip}" ]] && mode="static" || mode="dhcp"
  fi
  if [[ "${mode}" == "dhcp" ]]; then
    # Only touch netplan when something changes: every "netplan apply" drops the DHCP lease and asks again, and a
    # DHCP server may then hand out another address.
    local changed=""
    [[ -f "${DHCP_NETPLAN_FILE}" ]] || { write_dhcp_netplan; changed=1; }
    for f in "${STATIC_NETPLAN_FILE}" "${BOOTSTRAP_NETPLAN_FILE}"; do
      [[ -f "${f}" ]] && { rm -f "${f}"; changed=1; }
    done
    if [[ -n "${changed}" ]]; then
      echo "[firstboot] Network: DHCP (configuration updated)."
      netplan generate || true
      netplan apply || true
    else
      echo "[firstboot] Network: DHCP (unchanged; keeping the current lease)."
    fi
    wait_for_address 60 || echo "[firstboot] WARN: no address from DHCP yet."
    return 0
  fi

  if [[ -z "${static_ip}" || -z "${iface}" ]]; then
    return 0
  fi

  if [[ "${static_ip}" != */* ]]; then
    if [[ -n "${netmask}" ]]; then
      case "${netmask}" in
        255.255.255.255) prefix="32" ;;
        255.255.255.254) prefix="31" ;;
        255.255.255.252) prefix="30" ;;
        255.255.255.248) prefix="29" ;;
        255.255.255.240) prefix="28" ;;
        255.255.255.224) prefix="27" ;;
        255.255.255.192) prefix="26" ;;
        255.255.255.128) prefix="25" ;;
        255.255.255.0) prefix="24" ;;
        255.255.254.0) prefix="23" ;;
        255.255.252.0) prefix="22" ;;
        255.255.248.0) prefix="21" ;;
        255.255.240.0) prefix="20" ;;
        255.255.224.0) prefix="19" ;;
        255.255.192.0) prefix="18" ;;
        255.255.128.0) prefix="17" ;;
        255.255.0.0) prefix="16" ;;
        255.254.0.0) prefix="15" ;;
        255.252.0.0) prefix="14" ;;
        255.248.0.0) prefix="13" ;;
        255.240.0.0) prefix="12" ;;
        255.224.0.0) prefix="11" ;;
        255.192.0.0) prefix="10" ;;
        255.128.0.0) prefix="9" ;;
        255.0.0.0) prefix="8" ;;
        *) prefix="24" ;;
      esac
    else
      prefix="24"
    fi
    static_ip="${static_ip}/${prefix}"
  fi

  if [[ -n "${dns_csv}" ]]; then
    dns_yaml="$(echo "${dns_csv}" | awk -F',' '{for (i=1; i<=NF; i++) {gsub(/^[ \t]+|[ \t]+$/, "", $i); printf "%s\"%s\"", (i==1 ? "" : ", "), $i}}')"
  fi

  cat > "${STATIC_NETPLAN_FILE}" <<EOF
network:
  version: 2
  ethernets:
    ${iface}:
      dhcp4: false
      addresses:
        - ${static_ip}
EOF

  if [[ -n "${gateway}" ]]; then
    cat >> "${STATIC_NETPLAN_FILE}" <<EOF
      routes:
        - to: default
          via: ${gateway}
EOF
  fi

  if [[ -n "${dns_yaml}" ]]; then
    cat >> "${STATIC_NETPLAN_FILE}" <<EOF
      nameservers:
        addresses: [${dns_yaml}]
EOF
  fi

  # A static address replaces DHCP: netplan would otherwise also run DHCP on the interface.
  rm -f "${BOOTSTRAP_NETPLAN_FILE}" "${DHCP_NETPLAN_FILE}" || true
  netplan generate
  netplan apply
}

# Outbound access needed by first boot (Ubuntu packages, Docker install, container images).
# Optional sites only produce a warning: the bundled dashboards are used on first boot and the
# Telegraf package can be fetched later from the landing page.
REQUIRED_SITES=(
  "http://archive.ubuntu.com/ubuntu/"
  "http://security.ubuntu.com/ubuntu/"
  "https://download.docker.com/linux/ubuntu/gpg"
  "https://registry-1.docker.io/v2/"
  "https://auth.docker.io/token"
)
OPTIONAL_SITES=(
  "https://api.github.com/repos/influxdata/telegraf/releases/latest"
)

# Fail fast with a clear console message when the appliance has no internet access, instead
# of failing partway through the Docker installation. Retries for up to 2 minutes while the
# network settles, showing progress on the console banner. Sites are probed in parallel with
# short timeouts, so even with an unreachable DNS server each attempt takes ~8 seconds.
# Any HTTP answer (even 401/404) counts as reachable.
probe_sites() {
  # Prints the unreachable sites (scheme://host), one per line.
  local dir="" site="" i=0
  dir="$(mktemp -d)"
  for site in "$@"; do
    ( curl -sS -o /dev/null -w '%{http_code}' --connect-timeout 5 --max-time 8 "${site}" > "${dir}/${i}" 2>/dev/null || true ) &
    i=$((i + 1))
  done
  wait
  i=0
  for site in "$@"; do
    [[ "$(cat "${dir}/${i}" 2>/dev/null)" =~ ^[1-5][0-9][0-9]$ ]] || echo "$(cut -d/ -f1-3 <<<"${site}")"
    i=$((i + 1))
  done
  rm -rf "${dir}"
}

check_internet_access() {
  local deadline=$(( $(date +%s) + 120 ))
  local attempt=0
  local failed=""
  local site=""

  while :; do
    attempt=$((attempt + 1))
    failed="$(probe_sites "${REQUIRED_SITES[@]}" | tr '\n' ' ' | sed 's/ $//')"
    [[ -z "${failed}" ]] && break
    echo "[firstboot] Internet check attempt ${attempt}: unreachable: ${failed}"
    (( $(date +%s) >= deadline )) && break
    write_issue_status "INITIALIZING" "Waiting for internet access (attempt ${attempt}, up to 2 minutes): cannot reach ${failed}"
    sleep 10
  done

  if [[ -n "${failed}" ]]; then
    get_runtime_network_details
    write_issue_status "FAILED" "No internet access: cannot reach ${failed}. First boot needs outbound HTTP/HTTPS (Ubuntu mirrors, Docker). Check gateway ${RUNTIME_GATEWAY}, DNS ${RUNTIME_DNS} and firewall/proxy rules, then reboot to retry (setup resumes automatically)."
    echo "[firstboot] ERROR: no internet access (${failed}); stopping before installation."
    exit 1
  fi
  echo "[firstboot] Internet check passed."
  write_issue_status "INITIALIZING" "Monitoring services setup is running. This can take 10-20 minutes."

  for site in $(probe_sites "${OPTIONAL_SITES[@]}"); do
    echo "[firstboot] WARN: optional site unreachable: ${site} (Telegraf package download will fail until it is reachable)."
  done
}

# Optional local override file (used by console-first setup).
if [[ -f "${CONFIG_FILE}" ]]; then
  # shellcheck source=/dev/null
  source "${CONFIG_FILE}"
fi

# The dashboard URL used by post-install update flows is baked in at build time
# (${DASHBOARD_URL_CONFIG_FILE}); DASHBOARDS_ZIP_URL in config.env overrides it.
if [[ -n "${DASHBOARDS_ZIP_URL:-}" ]]; then
  printf '%s\n' "${DASHBOARDS_ZIP_URL}" > "${DASHBOARD_URL_CONFIG_FILE}"
  chmod 644 "${DASHBOARD_URL_CONFIG_FILE}"
fi

create_appliance_login
# The login has a password of its own now (generated, or from config.env), so SSH may
# accept passwords (go-euc-ensure-ssh.sh checks this marker).
date -u +"%Y-%m-%dT%H:%M:%SZ" > "${CONSOLE_CONFIG_MARKER}"
chmod 600 "${CONSOLE_CONFIG_MARKER}"
# The image asks DHCP for an address at boot: give it a moment, so the banner shows the address, gateway and DNS.
wait_for_address 30 || true

write_issue_status "INITIALIZING" "Monitoring services setup is running. This can take 10-20 minutes."
# Network first: the package installs below need the configured address (DHCP or static).
apply_hostname_config
apply_network_config
bootstrap_dhcp_network
check_internet_access
ensure_firstboot_prereqs
configure_ssh_access

configure_upgrade_timer() {
  if [[ "${AUTO_UPGRADE_ENABLED:-false}" == "true" ]]; then
    systemctl daemon-reload || true
    systemctl enable --now go-euc-upgrade.timer || true
    echo "[firstboot] Automatic upgrade timer enabled."
  else
    echo "[firstboot] Automatic upgrade timer disabled (set AUTO_UPGRADE_ENABLED=true to enable)."
  fi
}

configure_web_file_host() {
  mkdir -p "${PUBLIC_DIR}" "${NGINX_CONF_DIR}" "${NGINX_CERT_DIR}" "${NGINX_ACME_WEBROOT}" "${NGINX_AUTH_DIR}"
  write_web_auth
  # Local-subnet allow-list for /config.txt (network config has been applied by now).
  "${LOCAL_ACCESS_SCRIPT}" || true

  cat > "${TELEGRAF_REFRESH_SCRIPT}" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

TELEGRAF_PUBLIC_DIR="/opt/influx-grafana/public/telegraf"
mkdir -p "${TELEGRAF_PUBLIC_DIR}"

resolve_latest_telegraf_windows_url() {
  local api_json=""
  local api_url=""
  local location=""
  local tag=""
  local version=""
  local candidate=""

  api_json="$(curl -fsSL -A "go-euc-appliance/1.0" -H "Accept: application/vnd.github+json" "https://api.github.com/repos/influxdata/telegraf/releases/latest" || true)"
  if [[ -n "${api_json}" ]]; then
    api_url="$(
      printf '%s' "${api_json}" | python3 - <<'PY'
import json
import sys
payload = sys.stdin.read()
try:
    data = json.loads(payload)
except Exception:
    print("")
    raise SystemExit(0)
for asset in data.get("assets", []):
    name = str(asset.get("name", "")).lower()
    url = str(asset.get("browser_download_url", ""))
    if "windows_amd64" in name and name.endswith(".zip") and url:
        print(url)
        raise SystemExit(0)
print("")
PY
    )"
    if [[ -n "${api_url}" ]]; then
      printf '%s' "${api_url}"
      return 0
    fi
  fi

  location="$(
    curl -fsSLI -A "go-euc-appliance/1.0" "https://github.com/influxdata/telegraf/releases/latest" \
      | awk 'BEGIN{IGNORECASE=1} /^location:/ {print $2}' \
      | tr -d '\r' \
      | tail -n1
  )"
  tag="${location##*/}"
  version="${tag#v}"

  # InfluxData publishes the Windows build on its own download server, not as a GitHub release asset; the GitHub URL
  # stays as a fallback. A HEAD request each, quietly: a 404 on the fallback isn't an error.
  for candidate in \
    "https://dl.influxdata.com/telegraf/releases/telegraf-${version}_windows_amd64.zip" \
    "https://github.com/influxdata/telegraf/releases/download/${tag}/telegraf-${version}_windows_amd64.zip"
  do
    if [[ -n "${tag}" && -n "${version}" ]] && curl -fsIL -o /dev/null "${candidate}"; then
      printf '%s' "${candidate}"
      return 0
    fi
  done

  return 1
}

download_url="$(resolve_latest_telegraf_windows_url || true)"

if [[ -z "${download_url}" ]]; then
  echo "Unable to resolve latest Telegraf windows_amd64 release asset URL." >&2
  exit 1
fi

output_pkg="${TELEGRAF_PUBLIC_DIR}/$(basename "${download_url}")"
tmp_pkg="$(mktemp /tmp/telegraf-windows-amd64-XXXXXX.zip)"

if ! curl -fLSs "${download_url}" -o "${tmp_pkg}"; then
  rm -f "${tmp_pkg}" || true
  echo "Failed to download ${download_url}" >&2
  exit 1
fi

install -m 0644 "${tmp_pkg}" "${output_pkg}"
rm -f "${tmp_pkg}" || true
cp -f "${output_pkg}" "${TELEGRAF_PUBLIC_DIR}/telegraf_windows_amd64_latest.zip" || true

python3 - "${output_pkg}" "${TELEGRAF_PUBLIC_DIR}/telegraf.exe" <<'PY'
import sys
import zipfile

zip_path = sys.argv[1]
exe_out = sys.argv[2]
member = None

with zipfile.ZipFile(zip_path) as zf:
    for name in zf.namelist():
        lower = name.lower()
        if lower.endswith("/telegraf.exe") or lower == "telegraf.exe":
            member = name
            break
    if member is None:
        raise RuntimeError("telegraf.exe not found in downloaded archive")
    with zf.open(member) as src, open(exe_out, "wb") as dst:
        dst.write(src.read())
PY

echo "Downloaded: ${output_pkg}"
echo "Extracted: ${TELEGRAF_PUBLIC_DIR}/telegraf.exe"
EOF
  chmod 755 "${TELEGRAF_REFRESH_SCRIPT}"

  cat > "${LE_RENEW_SCRIPT}" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

CONFIG_FILE="/etc/go-euc/config.env"
NGINX_CERT_DIR="/opt/influx-grafana/nginx/certs"
ACME_WEBROOT="/opt/influx-grafana/nginx/acme"
LETSENCRYPT_DOMAIN="${APPLIANCE_LETSENCRYPT_DOMAIN:-}"
LETSENCRYPT_EMAIL="${APPLIANCE_LETSENCRYPT_EMAIL:-}"

if [[ -f "${CONFIG_FILE}" ]]; then
  # shellcheck source=/dev/null
  source "${CONFIG_FILE}"
  LETSENCRYPT_DOMAIN="${APPLIANCE_LETSENCRYPT_DOMAIN:-${LETSENCRYPT_DOMAIN}}"
  LETSENCRYPT_EMAIL="${APPLIANCE_LETSENCRYPT_EMAIL:-${LETSENCRYPT_EMAIL}}"
fi

if [[ -z "${LETSENCRYPT_DOMAIN}" || -z "${LETSENCRYPT_EMAIL}" ]]; then
  cat <<MSG
Let's Encrypt not configured.
Set APPLIANCE_LETSENCRYPT_DOMAIN and APPLIANCE_LETSENCRYPT_EMAIL in /etc/go-euc/config.env.
MSG
  exit 1
fi

if ! command -v certbot >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -y
  apt-get install -y certbot
fi

mkdir -p "${NGINX_CERT_DIR}" "${ACME_WEBROOT}"

certbot certonly \
  --webroot -w "${ACME_WEBROOT}" \
  --domain "${LETSENCRYPT_DOMAIN}" \
  --email "${LETSENCRYPT_EMAIL}" \
  --agree-tos \
  --non-interactive \
  --keep-until-expiring

# Register the deploy hook so certbot.timer renewals are copied into nginx automatically.
DEPLOY_HOOK="/usr/local/bin/go-euc-letsencrypt-deploy-hook.sh"
mkdir -p /etc/letsencrypt/renewal-hooks/deploy
ln -sf "${DEPLOY_HOOK}" /etc/letsencrypt/renewal-hooks/deploy/go-euc-nginx.sh
systemctl enable --now certbot.timer >/dev/null 2>&1 || true

# Apply the current certificate now (certbot skips hooks when nothing was renewed).
RENEWED_LINEAGE="/etc/letsencrypt/live/${LETSENCRYPT_DOMAIN}" "${DEPLOY_HOOK}"

echo "Let's Encrypt certificate is active for ${LETSENCRYPT_DOMAIN}."
EOF
  chmod 755 "${LE_RENEW_SCRIPT}"

  cat > "${NGINX_CERT_SETUP_SCRIPT}" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

NGINX_CERT_DIR="/opt/influx-grafana/nginx/certs"
CONFIG_FILE="/etc/go-euc/config.env"

mkdir -p "${NGINX_CERT_DIR}"

if [[ ! -s "${NGINX_CERT_DIR}/selfsigned.key" || ! -s "${NGINX_CERT_DIR}/selfsigned.crt" ]]; then
  CN="$(hostname -f 2>/dev/null || hostname)"
  openssl req -x509 -nodes -newkey rsa:4096 -days 825 \
    -subj "/CN=${CN}" \
    -keyout "${NGINX_CERT_DIR}/selfsigned.key" \
    -out "${NGINX_CERT_DIR}/selfsigned.crt"
fi

install -m 0644 "${NGINX_CERT_DIR}/selfsigned.crt" "${NGINX_CERT_DIR}/cert.pem"
install -m 0600 "${NGINX_CERT_DIR}/selfsigned.key" "${NGINX_CERT_DIR}/key.pem"

EOF
  chmod 755 "${NGINX_CERT_SETUP_SCRIPT}"

  cat > "${NGINX_CONF_DIR}/default.conf" <<'EOF'
# The HTTP -> HTTPS redirect below includes the HTTPS port when it is not 443; it is rewritten
# by go-euc-set-ports (landing page: Setup > 2 Web ports).
# InfluxDB UI and API on InfluxDB's usual port, over TLS (for tools that want InfluxDB at the
# root of a host:port). The web UI also runs under /influx/ on the web server, below.
include /etc/nginx/auth/sso-http.conf;
include /etc/nginx/auth/garage-http*.conf;

# GO-EUC Web: the image since December 2026 (nginx, unprivileged) listens on 8080; the older one on 80. Both are
# listed so the site keeps working whichever image runs (go-euc-local-access.sh adds this to older configs).
upstream goeucweb_site {
  server goeucweb:8080;
  server goeucweb:80 backup;
}

server {
  listen 8086 ssl;
  listen [::]:8086 ssl;
  server_name _;

  ssl_certificate /etc/nginx/certs/cert.pem;
  ssl_certificate_key /etc/nginx/certs/key.pem;
  ssl_protocols TLSv1.2 TLSv1.3;
  ssl_ciphers HIGH:!aNULL:!MD5;
  # Telegraf batches and Proxmox Metric Server pushes (default max body 25 MB).
  client_max_body_size 32m;

  location / {
    proxy_pass http://influxdb:8086;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_read_timeout 300s;
  }
}

server {
  listen 80;
  listen [::]:80;
  server_name _;

  location ^~ /.well-known/acme-challenge/ {
    root /var/www/acme;
    default_type "text/plain";
  }

  location / {
    return 301 https://$host$request_uri;
  }
}

server {
  listen 443 ssl;
  listen [::]:443 ssl;
  server_name _;

  ssl_certificate /etc/nginx/certs/cert.pem;
  ssl_certificate_key /etc/nginx/certs/key.pem;
  ssl_protocols TLSv1.2 TLSv1.3;
  ssl_ciphers HIGH:!aNULL:!MD5;

  location ^~ /.well-known/acme-challenge/ {
    root /var/www/acme;
    default_type "text/plain";
  }

  include /etc/nginx/auth/sso-server.conf;
  include /etc/nginx/auth/garage-server*.conf;

  location /grafana/ {
    auth_request /goeuc-gate;
    error_page 401 = @goeuc_signin;
    auth_request_set $goeuc_user $upstream_http_x_auth_request_email;
    proxy_set_header X-WEBAUTH-USER $goeuc_user;
    proxy_set_header X-WEBAUTH-ROLE Admin;
    proxy_pass http://grafana:3000/grafana/;
    # Long dashboard queries (OBUX scores: over a minute): past the 60 s default, and past
    # Grafana's own 180 s data source timeout so its error shows instead of a bare 504.
    proxy_read_timeout 300s;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
  }

  # InfluxDB API and web UI under /influx (Telegraf clients, Proxmox Metric Server "API Path Prefix").
  # InfluxDB has no base-path option, so the prefix is stripped here (trailing slash on
  # proxy_pass), and the UI's page and script loader are rewritten to load from /influx/; its
  # API calls go to /api/v2/ below, and its /health check to /health (sso-server.conf, with /ping and /ready: open, for InfluxDB clients).
  # InfluxDB API at the root of 443 as well (/api/v2/...), for clients that need InfluxDB at a
  # plain https://host address (e.g. benchmarkle, OBUX). More specific than /api/ below, which is
  # the appliance's own API. Token-protected, like /influx/.
  location /api/v2/ {
    # From outside: an API token, or the appliance's sign-in (go-euc-sso.py).
    auth_request /goeuc-influx-gate;
    error_page 401 = @goeuc_signin;
    client_max_body_size 32m;
    proxy_pass http://influxdb:8086;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
  }

  location /influx/ {
    # From outside: an API token, or the appliance's sign-in (go-euc-sso.py).
    auth_request /goeuc-influx-gate;
    error_page 401 = @goeuc_signin;
    # Telegraf batches and Proxmox Metric Server pushes (default max body 25 MB) exceed nginx's 1 MB default.
    client_max_body_size 32m;
    proxy_pass http://influxdb:8086/;
    # InfluxDB's web interface under /influx/ (go-euc-sso.py): its page and script loader are told the path.
    proxy_set_header Accept-Encoding "";
    sub_filter_types text/javascript application/javascript;
    sub_filter_once off;
    sub_filter '<base href="/">' '<base href="/influx/">';
    sub_filter '<base href="">' '';
    sub_filter 'data-basepath=""' 'data-basepath="/influx"';
    sub_filter 'src="/' 'src="/influx/';
    sub_filter 'href="/favicon' 'href="/influx/favicon';
    sub_filter 'o.p="/"' 'o.p="/influx/"';
    # Its query service worker (a script under /influx/) works on /api/v2/query.
    add_header Service-Worker-Allowed "/api/v2/";
    # Not kept by Cloudflare or the browser: a copy from before the rewrite leaves the page blank.
    proxy_hide_header Cache-Control;
    add_header Cache-Control "private, no-cache" always;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
  }

  # Portainer's --base-url only changes the links it generates; it still serves from its root,
  # so the /portainer prefix is stripped here. WebSocket headers are needed for container consoles.
  location /portainer/ {
    auth_request /goeuc-gate;
    error_page 401 = @goeuc_signin;
    proxy_pass https://portainer:9443/;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
    proxy_ssl_verify off;
  }

  location = /goeucweb {
    return 301 /goeucweb/;
  }

  location /goeucweb/ {
    auth_request /goeuc-gate;
    error_page 401 = @goeuc_signin;
    proxy_pass http://goeucweb_site/;
    # Its redirects are root-relative (/news/): keep them under /goeucweb/.
    proxy_redirect / /goeucweb/;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
  }

  # ISO uploads (On-Prem Providers > Installation ISOs): the page sends 16 MB chunks, the rest of /api/ keeps 1 MB.
  location = /api/iso/upload {
    auth_basic $goeuc_basic;
    auth_basic_user_file /etc/nginx/auth/htpasswd;
    auth_request /goeuc-gate;
    error_page 401 = @goeuc_signin;
    client_max_body_size 20m;
    proxy_pass http://unix:/run/go-euc/api.sock:/api/iso/upload;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
  }

  # Backup uploads (Maintenance > Backups): 16 MB chunks too.
  location = /api/backups/upload {
    auth_basic $goeuc_basic;
    auth_basic_user_file /etc/nginx/auth/htpasswd;
    auth_request /goeuc-gate;
    error_page 401 = @goeuc_signin;
    client_max_body_size 20m;
    proxy_pass http://unix:/run/go-euc/api.sock:/api/backups/upload;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
  }

  location /api/ {
    auth_basic $goeuc_basic;
    auth_basic_user_file /etc/nginx/auth/htpasswd;
    auth_request /goeuc-gate;
    error_page 401 = @goeuc_signin;
    # Full appliance updates can run for a long time; don't cut the browser off at 60s.
    proxy_read_timeout 7200s;
    proxy_send_timeout 7200s;
    # The API backend (go-euc-webfiles.py) has no login of its own: nginx reaches it only through
    # a Unix socket shared with this container, never over the network.
    proxy_pass http://unix:/run/go-euc/api.sock:/api/;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
  }

  # Telegraf downloads: a signed-in browser (session), or the appliance username and password (Windows machines),
  # with a file listing (the folder has no index.html, so without autoindex /telegraf/ itself would return 403).
  location ^~ /telegraf/ {
    limit_req zone=goeuc_files burst=20 nodelay;
    satisfy any;
    auth_request /goeuc-telegraf-session;
    auth_basic "GO-EUC Appliance";
    auth_basic_user_file /etc/nginx/auth/htpasswd;
    root /usr/share/nginx/html;
    autoindex on;
    autoindex_exact_size off;
    autoindex_localtime on;
  }

  # config.txt contains appliance credentials: no login, but only for clients on the
  # appliance's local subnet(s). The allow-list is generated by go-euc-local-access.sh;
  # if it is missing, the glob matches nothing and everyone is denied.
  location = /config.txt {
    auth_basic off;
    if ($goeuc_tunnel) { return 403; }
    # Never through the GO-EUC tunnel (above), and a reverse proxy's requests come from its own (often local) address: anything that passed through one
    # (it adds X-Forwarded-For or Forwarded) is refused, so the file never reaches the internet that way.
    if ($http_x_forwarded_for) { return 403; }
    if ($http_forwarded) { return 403; }
    include /etc/nginx/auth/local-subnets*.conf;
    deny all;
    root /usr/share/nginx/html;
    default_type text/plain;
  }

  location / {
    auth_basic $goeuc_basic;
    auth_basic_user_file /etc/nginx/auth/htpasswd;
    auth_request /goeuc-gate;
    error_page 401 = @goeuc_signin;
    root /usr/share/nginx/html;
    index index.html;
    try_files $uri $uri/ =404;
  }
}
EOF

  # GO-EUC branding (logo, favicon) for the landing page.
  mkdir -p "${PUBLIC_DIR}/assets"
  cp -f /opt/go-euc-installer/web/assets/* "${PUBLIC_DIR}/assets/" 2>/dev/null || true
  chmod 755 "${PUBLIC_DIR}/assets"; chmod 644 "${PUBLIC_DIR}/assets/"* 2>/dev/null || true
  # The sign-in page (/login, served without a login; go-euc-sso.py render also keeps it up to date).
  if [[ -d /opt/go-euc-installer/web/login ]]; then
    mkdir -p "${PUBLIC_DIR}/login"
    cp -f /opt/go-euc-installer/web/login/* "${PUBLIC_DIR}/login/"
    chmod 755 "${PUBLIC_DIR}/login"; chmod 644 "${PUBLIC_DIR}/login/"*
  fi
  # Research Builder (Testing > Run a research > Design a research): a static page behind the appliance login.
  if [[ -d /opt/go-euc-installer/web/builder ]]; then
    mkdir -p "${PUBLIC_DIR}/builder"
    cp -f /opt/go-euc-installer/web/builder/* "${PUBLIC_DIR}/builder/"
    chmod 755 "${PUBLIC_DIR}/builder"; chmod 644 "${PUBLIC_DIR}/builder/"*
  fi

  cat > "${PUBLIC_INDEX_FILE}" <<'EOF'
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>GO-EUC Appliance</title>
  <link rel="icon" type="image/x-icon" sizes="32x32" href="/assets/favicon.ico">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;700;900&display=swap" rel="stylesheet">
  <style>
    /* GO-EUC website look (go-euc.com): dark background, lime accent, Inter. */
    :root {
      --bg: #0f0e15; --bg-deep: #09080f; --panel: #17151e; --accent: #b8ec4e; --accent-hover: #c4f066;
      --text: #eee; --muted: #aaa; --line: rgba(255,255,255,.1); --danger: #ff8182;
      --font: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", "Helvetica Neue", sans-serif;
    }
    * { box-sizing: border-box; }
    body { font-family: var(--font); font-size: 16px; line-height: 1.6; margin: 0; background: var(--bg); color: var(--text);
           -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; }
    a { color: var(--text); text-decoration: none; transition: all .2s; }
    a:hover { color: var(--accent); }
    p a, .hint a, td a { border-bottom: 2px solid rgba(184,236,78,.45); }
    p a:hover, .hint a:hover { border-color: var(--accent); color: var(--text); }
    code { font-size: .88em; padding: .1em .35em; border-radius: 4px; background: rgba(255,255,255,.08); color: #f5f5f5; }

    .top { background: linear-gradient(180deg, var(--bg-deep) 0%, var(--bg) 100%); }
    header { color: #fff; }
    .header__inner { max-width: 1340px; margin: 0 auto; padding: 40px 20px 0; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 16px; }
    .logo { display: flex; align-items: center; gap: 14px; }
    .logo img { max-height: 40px; display: block; }
    .logo span { font-size: 12px; font-weight: 700; letter-spacing: 1px; text-transform: uppercase; color: var(--muted);
                 padding: 4px 10px; border: 2px solid rgba(255,255,255,.2); border-radius: 24px; }
    nav a { font-size: 12px; font-weight: 700; letter-spacing: 1px; text-transform: uppercase; margin-left: 24px; }
    nav a:first-child { margin-left: 0; }
    nav a.signout { color: var(--accent); }
    nav a.signout:hover { color: #fff; }
    .hero { max-width: 1340px; margin: 0 auto; padding: 72px 20px 40px; }
    .hero h1 { font-size: 48px; line-height: 1.05; font-weight: 900; letter-spacing: -1.5px; color: #fff; margin: 0 0 12px; }
    .hero p { font-size: 18px; color: var(--muted); margin: 0; max-width: 760px; }

    main { max-width: 1340px; margin: 0 auto; padding: 0 20px 48px; }
    .layout { display: grid; grid-template-columns: minmax(0, 1fr); gap: 32px; }
    .content > section:first-child { margin-top: 16px; }
    section { margin-top: 56px; scroll-margin-top: 1rem; }
    section > h2 { position: relative; display: inline-block; padding-left: 8px; margin: 0 0 24px; font-size: 24px; line-height: 1; font-weight: 900; letter-spacing: -0.5px; color: #fff; z-index: 0; }
    section > h2::after { content: ""; position: absolute; left: 0; top: 50%; z-index: -1; transform: translateY(-50%); width: 106px; height: 38px;
                          border-radius: 4px 0 0 4px; background: linear-gradient(90deg, #b8ec4e -5.19%, rgba(15,14,21,0) 100%); }
    section > p.lead { color: var(--muted); margin: -8px 0 20px; }
    .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(250px, 1fr)); gap: 24px; }
    /* Every group of cards uses the same grid: the same width and number of cards per row in every section (three on a
       wide screen, two next to the Activity panel on a laptop); cards in a row are as tall as the tallest. */
    .grid.wide { grid-template-columns: repeat(auto-fill, minmax(380px, 1fr)); align-items: stretch; }
    .grid.wide > .card.span { grid-column: 1 / -1; }
    .card { background: var(--panel); border-radius: 16px; padding: 24px; box-shadow: 0 5px 10px 0 rgba(0,0,0,.5); }
    .update-banner { background: var(--panel); border-left: 4px solid var(--danger); border-radius: 12px; padding: 16px 20px; margin: 0 0 28px; box-shadow: 0 5px 10px 0 rgba(0,0,0,.5); }
    .update-banner p { margin: 0 0 10px; color: #fff; }
    .monitor { border-top: 1px solid var(--line); margin-top: 18px; padding-top: 4px; }
    .monitor details > summary { cursor: pointer; color: var(--muted); font-size: 14px; margin: 8px 0; }
    .card h3 { margin: 0 0 8px; font-size: 20px; line-height: 1.2; font-weight: 900; letter-spacing: -0.5px; color: #fff; display: flex; align-items: center; gap: .5rem; flex-wrap: wrap; }
    .card p { margin: .35rem 0; color: #ddd; }
    a.tile { display: block; color: inherit; border: 2px solid transparent; transition: transform .2s ease, border-color .2s ease; }
    a.tile:hover { transform: translateY(-5px); border-color: var(--accent); color: inherit; }
    a.tile p { color: var(--muted); font-size: 14px; }
    a.tile .go { display: inline-block; margin-top: 10px; color: var(--accent); font-size: 12px; font-weight: 700; letter-spacing: 1px; text-transform: uppercase; }

    label { display: block; font-weight: 700; font-size: 14px; margin: 14px 0 6px; color: #fff; }
    label.check { font-weight: 500; display: flex; gap: .55rem; align-items: center; color: var(--text); }
    input[type=radio], input[type=checkbox] { accent-color: var(--accent); width: 16px; height: 16px; }
    input[type=text], input[type=email], input[type=password], textarea { width: 100%; padding: 14px 16px; font-family: var(--font); font-size: 15px; font-weight: 500;
      color: var(--text); background: var(--bg-deep); border: 2px solid transparent; border-radius: 8px; outline: none; transition: border-color .2s ease-in-out; }
    select { width: 100%; padding: 14px 16px; font-family: var(--font); font-size: 15px; font-weight: 500; color: var(--text);
             background: var(--bg-deep); border: 2px solid transparent; border-radius: 8px; outline: none; }
    select:focus { border-color: var(--accent); }
    input::placeholder { color: #777; }
    input:focus { border-color: var(--accent); }
    button { font-family: var(--font); padding: 14px 24px; font-size: 14px; font-weight: 700; line-height: 1; cursor: pointer; border: none; border-radius: 8px;
             color: #fff; background: var(--bg-deep); margin: 16px 8px 0 0; transition: all .2s; }
    button:hover { color: var(--bg-deep); background: var(--accent); }
    button.primary { color: var(--bg-deep); background: var(--accent); }
    button.primary:hover { background: var(--accent-hover); }
    button:disabled { opacity: .5; cursor: wait; }
    .hint { color: var(--muted); font-size: 13px; line-height: 1.5; margin-top: 12px; }
    .badge { font-size: 12px; line-height: 1; font-weight: 700; padding: 5px 10px; border-radius: 24px; border: 2px solid rgba(255,255,255,.2); color: var(--muted); }
    .badge.ok { border-color: var(--accent); color: var(--accent); }
    .badge.err { border-color: var(--danger); color: var(--danger); }
    pre { background: var(--bg-deep); color: #e6edf3; padding: 20px; border-radius: 16px; white-space: pre-wrap; max-height: 460px; overflow: auto; margin: 12px 0 0; font-size: 13px; }
    pre.cmd { font-size: 12px; padding: 12px; border-radius: 8px; word-break: break-all; }
    details { margin-top: 18px; border-top: 1px solid var(--line); padding-top: 12px; }
    summary { cursor: pointer; font-weight: 700; color: #fff; }
    summary:hover { color: var(--accent); }
    table.kv { border-collapse: collapse; font-size: 13px; margin-top: 8px; width: 100%; }
    table.kv td { border-top: 1px solid var(--line); padding: 6px 8px; vertical-align: top; word-break: break-all; }
    table.kv td:first-child { color: var(--muted); white-space: nowrap; width: 1%; }
    table.scan { border-collapse: collapse; font-size: 13px; margin-top: 12px; width: 100%; }
    table.scan th { text-align: left; color: var(--muted); font-weight: 700; padding: 6px 8px; }
    table.scan td { border-top: 1px solid var(--line); padding: 6px 8px; vertical-align: top; }
    table.scan td.bad { color: var(--danger); font-weight: 700; }
    table.scan td .sub { color: var(--muted); font-size: 12px; }
    table.scan td.actions { white-space: nowrap; text-align: right; }
    table.scan td.actions button { margin: 0 0 4px 6px; }
    .scan-findings { margin-top: 8px; }
    .scan-findings details { margin-top: 8px; }
    .scan-findings ul { margin: 8px 0 0; padding-left: 18px; font-size: 13px; line-height: 1.6; }
    .scan-findings li span { color: var(--muted); }

    /* Setup: numbered steps under small sub-headings. Cloud Providers: Azure, AWS and Google Cloud cards side by side. */
    h3.subhead { margin: 36px 0 14px; font-size: 12px; font-weight: 700; letter-spacing: 1px; text-transform: uppercase; color: var(--muted); }
    section > p.lead + h3.subhead { margin-top: 8px; }
    .step__no { display: inline-grid; place-items: center; width: 28px; height: 28px; border-radius: 50%; flex: none;
                background: var(--accent); color: var(--bg-deep); font-size: 15px; font-weight: 900; letter-spacing: 0; }
    .card h4 { margin: 22px 0 6px; font-size: 16px; line-height: 1.2; font-weight: 900; color: #fff; display: flex; align-items: center; gap: .5rem; flex-wrap: wrap; }
    .clouds { margin-top: 16px; }
    .panel { background: var(--bg-deep); border-radius: 12px; padding: 20px; min-width: 0; }
    .panel h4 { margin-top: 0; }
    .panel input[type=text], .panel select { background: var(--panel); }
    .panel button:not(.primary) { background: var(--panel); }
    .panel button:not(.primary):hover { background: var(--accent); }
    .hint.warn { color: #f0b429; }
    fieldset.bare { border: 0; padding: 0; margin: 0; min-width: 0; }
    fieldset.bare:disabled button, fieldset.bare:disabled input { opacity: .45; cursor: not-allowed; }
    /* Collapsible sections and Setup steps: the whole heading row (or Enter/Space on it) folds; the badges stay visible. */
    .fold { cursor: pointer; user-select: none; }
    .fold:focus-visible, .fold-btn:focus-visible { outline: 2px solid var(--accent); outline-offset: 4px; border-radius: 8px; }
    section > h2.fold { display: flex; align-items: center; gap: 14px; }
    .fold-btn { display: inline-grid; place-items: center; width: 32px; height: 32px; padding: 0; margin: 0; border: none; border-radius: 50%; flex: none;
                background: rgba(184,236,78,.14); color: var(--accent); font-size: 22px; line-height: 1; transition: background .2s, color .2s; }
    .fold-btn svg { display: block; width: 1em; height: 1em; transition: transform .2s ease; }
    .fold:hover .fold-btn, .fold-btn:hover { background: var(--accent); color: var(--bg-deep); }
    .card h3 .fold-btn { width: 28px; height: 28px; font-size: 17px; margin-left: auto; }
    .card.step > h3.fold:hover { color: var(--accent-hover); }
    .collapsed > .fold .fold-btn svg { transform: rotate(-90deg); }
    section.collapsed > :not(h2) { display: none; }
    section.collapsed > h2 { margin-bottom: 0; }
    .card.step.collapsed > :not(h3) { display: none; }
    .card.step.collapsed > h3 { margin-bottom: 0; }
    .grid > .card.step.collapsed { align-self: start; }
    section > h2 .fold-btn { background: rgba(9,8,15,.65); }
    section > h2.fold:hover .fold-btn { background: var(--accent); color: var(--bg-deep); }
    /* Testing: one full-width card, the run form on the left, runs and pull requests on the right. */
    .run-cols { display: grid; grid-template-columns: minmax(0, 1.1fr) minmax(0, 1fr); gap: 36px; }
    .run-cols > div > details:first-child { margin-top: 0; border-top: none; padding-top: 0; }
    @media (max-width: 900px) { .run-cols { grid-template-columns: minmax(0, 1fr); } }

    /* Activity: a panel on the right (below the page on narrow screens), newest action first. */
    aside#activity { background: var(--panel); border-radius: 16px; padding: 20px; box-shadow: 0 5px 10px 0 rgba(0,0,0,.5);
                     display: flex; flex-direction: column; min-height: 0; margin-top: 56px; scroll-margin-top: 1rem; }
    .act-head { display: flex; align-items: center; gap: 10px; }
    .act-head h2 { margin: 0; flex: 1; font-size: 20px; font-weight: 900; letter-spacing: -0.5px; color: #fff; }
    /* Folded Activity: its entries are hidden; on wide screens the panel becomes a slim strip on the right edge. */
    body.act-folded #activityLog, body.act-folded #activityEmpty, body.act-folded #activityClear,
    body.act-folded .act-tabs, body.act-folded #activityTabEmpty { display: none; }
    /* Activity tabs: All, Running, Complete; the log hides the other entries by its data-tab. */
    .act-tabs { display: flex; gap: 6px; margin-top: 14px; flex-wrap: wrap; }
    .act-tabs button { padding: 6px 12px; margin: 0; font-size: 12px; border-radius: 24px; background: var(--bg-deep); color: var(--muted); }
    .act-tabs button:hover { background: var(--bg-deep); color: #fff; }
    .act-tabs button[aria-selected=true] { background: var(--accent); color: var(--bg-deep); }
    .act-tabs span { font-variant-numeric: tabular-nums; }
    #activityLog[data-tab=running] > .act:not(.running), #activityLog[data-tab=complete] > .act.running { display: none; }
    body.act-folded #activityToggle svg { transform: rotate(-90deg); }
    .badge.pulse { animation: act-pulse 1s ease-out 2; }
    @keyframes act-pulse { from { box-shadow: 0 0 0 0 rgba(184,236,78,.7); } to { box-shadow: 0 0 0 12px rgba(184,236,78,0); } }
    button.small { padding: 8px 12px; margin: 0; font-size: 12px; }
    .billing-row { display: flex; gap: 10px; align-items: center; }
    .billing-row select { flex: 1; min-width: 0; }
    .billing-help { margin-top: 12px; }
    .doc-links { margin-top: 0; }
    .billing-help summary { font-size: 14px; }
    .iso { border-top: 1px solid var(--line); padding: 14px 0; }
    .iso:first-child { border-top: none; }
    .iso__head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
    .iso__head strong { font-size: 15px; }
    .iso .hint { margin-top: 6px; }
    .iso__url { display: flex; align-items: center; gap: 8px; margin-top: 8px; min-width: 0; }
    .iso__url code { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
    .iso__actions { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 10px; }
    .iso__link { display: flex; gap: 8px; margin-top: 10px; }
    .iso__link[hidden] { display: none; }
    .iso__sha { word-break: break-all; }
    .iso__link input[type=text] { padding: 8px 12px; font-size: 13px; }
    .iso progress { width: 100%; height: 8px; margin-top: 8px; accent-color: var(--accent); }
    .iso-foot { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; border-top: 1px solid var(--line); padding-top: 14px; }
    .iso-foot .hint { flex: 1; margin: 0; }
    .runner-box { border-top: 1px solid var(--line); margin-top: 18px; padding-top: 2px; }
    /* Wizard pop-ups (Nutanix CE, VMware vSphere, Proxmox VE) */
    dialog.wizard { width: min(780px, 94vw); max-height: 90vh; padding: 0; border: none; border-radius: 16px; background: var(--panel);
                    color: var(--text); box-shadow: 0 20px 60px rgba(0,0,0,.6); flex-direction: column; }
    dialog.wizard[open] { display: flex; }
    dialog.wizard::backdrop { background: rgba(0,0,0,.65); }
    .wizard__head { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 22px 26px 0; }
    .wizard__head h2 { margin: 0; font-size: 24px; font-weight: 900; color: #fff; }
    .wizard__head button { margin: 0; }
    .wizard__steps { display: flex; gap: 8px; list-style: none; padding: 0 26px; margin: 16px 0 0; }
    .wizard__steps li { flex: 1; font-size: 12px; font-weight: 700; color: var(--muted); border-top: 3px solid rgba(255,255,255,.15); padding-top: 6px; }
    .wizard__steps li.done { border-color: rgba(184,236,78,.45); }
    .wizard__steps li.on { color: #fff; border-color: var(--accent); }
    .wizard__body { padding: 6px 26px 4px; overflow-y: auto; min-height: 0; }
    .wizard__body p:first-child { margin-top: 14px; }
    .wizard__foot { display: flex; justify-content: flex-end; gap: 10px; padding: 16px 26px 22px; border-top: 1px solid var(--line); margin-top: 12px; }
    .wizard__foot button { margin: 0; }
    .wizard .iso-pick { display: grid; grid-template-columns: 170px minmax(0, 1fr); gap: 10px; align-items: center; margin-top: 10px; }
    .wizard .iso-pick label { margin: 0; }
    ul.checks { list-style: none; padding: 0; margin: 12px 0 0; font-size: 13px; }
    ul.checks li { display: flex; gap: 10px; padding: 8px 0; border-top: 1px solid var(--line); }
    ul.checks .st { width: 18px; flex: none; font-weight: 900; text-align: center; }
    ul.checks .ok .st { color: var(--accent); } ul.checks .warn .st { color: #f0b429; } ul.checks .fail .st { color: var(--danger); }
    ul.checks .what { font-weight: 700; color: #fff; }
    ul.checks .why { color: var(--muted); word-break: break-word; }
    ul.checks a { font-weight: 700; }
    .billing-help ol { padding-left: 20px; margin: 8px 0 0; }
    .billing-help li { margin-bottom: 6px; }
    #activityLog { display: flex; flex-direction: column; gap: 10px; margin-top: 14px; overflow-y: auto; min-height: 0; max-height: 75vh; }
    .act { background: var(--bg-deep); border-radius: 12px; padding: 12px 14px; border-left: 3px solid rgba(255,255,255,.2); }
    .act.running, .act.ok { border-left-color: var(--accent); }
    .act.err { border-left-color: var(--danger); }
    .act__head { display: flex; align-items: flex-start; gap: 8px; cursor: pointer; font-weight: 700; font-size: 14px; color: #fff; }
    .act__title { flex: 1; min-width: 0; word-break: break-word; }
    .act__time { color: var(--muted); font-size: 12px; font-weight: 500; font-variant-numeric: tabular-nums; white-space: nowrap; }
    .act__icon { width: 14px; height: 14px; flex: none; margin-top: 2px; display: grid; place-items: center; font-size: 13px; line-height: 1; }
    .act.running .act__icon { border-radius: 50%; border: 2px solid rgba(184,236,78,.25); border-top-color: var(--accent); animation: act-spin .8s linear infinite; }
    .act.ok .act__icon { color: var(--accent); }
    .act.err .act__icon { color: var(--danger); }
    .act__status { font-size: 13px; color: var(--muted); margin-top: 6px; word-break: break-word; }
    .act__status code { font-size: 1.3em; color: #fff; }
    .act__bar { height: 3px; border-radius: 2px; margin-top: 8px; background: rgba(255,255,255,.08); overflow: hidden; display: none; }
    .act__bar span { display: block; height: 100%; width: 40%; background: var(--accent); border-radius: 2px; animation: act-slide 1.4s ease-in-out infinite; }
    .act__bar.det span { animation: none; transition: width .4s ease; }
    .act.running .act__bar { display: block; }
    .act pre { max-height: 320px; margin: 8px 0 0; padding: 10px; border-radius: 8px; font-size: 12px; background: #000; }
    .act ul.jobs { list-style: none; margin: 8px 0 0; padding: 0; font-size: 12px; }
    .act ul.jobs li { display: flex; gap: 6px; padding: 3px 0; border-top: 1px solid var(--line); }
    .act ul.jobs li span:last-child { color: var(--muted); margin-left: auto; text-align: right; }
    .act.collapsed pre, .act.collapsed ul.jobs { display: none; }
    @keyframes act-spin { to { transform: rotate(360deg); } }
    @keyframes act-slide { from { transform: translateX(-100%); } to { transform: translateX(250%); } }
    /* Wide screens: the panel is fixed to the right edge, full height; the page makes room for it. */
    @media (min-width: 1180px) {
      body { padding-right: 420px; }
      nav a[href="#activity"] { display: none; }
      aside#activity { position: fixed; top: 0; right: 0; bottom: 0; width: 420px; margin: 0; border-radius: 0;
                       box-shadow: -5px 0 15px 0 rgba(0,0,0,.5); z-index: 10; padding: 24px 20px; }
      #activityLog { max-height: none; flex: 1; }
      #activityToggle svg { transform: rotate(-90deg); }
      body.act-folded { padding-right: 48px; }
      body.act-folded aside#activity { width: 48px; padding: 16px 0; align-items: center; cursor: pointer; }
      body.act-folded .act-head { flex-direction: column; gap: 16px; }
      body.act-folded .act-head h2 { writing-mode: vertical-rl; flex: none; font-size: 16px; letter-spacing: 1px; }
      body.act-folded #activityBadge { writing-mode: vertical-rl; padding: 10px 5px; }
      body.act-folded #activityToggle svg { transform: rotate(90deg); }
    }
    footer { border-top: 2px solid var(--bg-deep); margin-top: 64px; }
    footer .footer__inner { max-width: 1340px; margin: 0 auto; padding: 32px 20px; display: flex; justify-content: space-between; flex-wrap: wrap; gap: 12px;
                            color: var(--muted); font-size: 13px; }
    @media (max-width: 760px) {
      nav a { margin: 0 16px 0 0; }
      .hero h1 { font-size: 32px; }
      .grid.wide { grid-template-columns: 1fr; }
    }
  </style>
</head>
<body>
  <div class="top">
  <header>
    <div class="header__inner">
      <a class="logo" href="/" title="GO-EUC Appliance">
        <img src="/assets/goeuc-logo-white.png" alt="GO-EUC">
        <span>Appliance</span>
      </a>
      <nav>
        <a href="#services">Services</a>
        <a href="#setup">Setup</a>
        <a href="#clouds">Cloud Providers</a>
        <a href="#onprem">On-Prem Providers</a>
        <a href="#testing">Testing</a>
        <a href="#telegraf">Telegraf</a>
        <a href="#maintenance">Maintenance</a>
        <a href="#activity">Activity</a>
        <a href="/login" id="signOut" class="signout" hidden>Sign out</a>
      </nav>
    </div>
  </header>
  <div class="hero">
    <h1>GO-EUC Appliance</h1>
    <p>Performance monitoring for EUC testing: InfluxDB, Grafana and Telegraf collectors.</p>
  </div>
  </div>
  <main class="layout">
    <div class="content">
    <div class="update-banner" id="updateBanner" hidden>
      <p id="updateBannerText"></p>
      <div class="iso__actions">
        <button id="updateBannerBtn" class="primary" type="button" hidden>Update appliance</button>
        <a id="updateBannerNotes" href="#" target="_blank" rel="noopener" hidden>What's new</a>
        <a href="#maintenance">Maintenance</a>
      </div>
    </div>
    <section id="services">
      <h2>Services</h2>
      <div class="grid">
        <a class="card tile" href="/grafana/">
          <h3>Grafana</h3>
          <p>Dashboards for test runs and realtime performance.</p>
          <span class="go">Open &rarr;</span>
        </a>
        <a class="card tile" id="influxTile" href="/influx/">
          <h3>InfluxDB</h3>
          <p>Time-series database (Tests, Performance, OBUX and Proxmox buckets), with its own login.</p>
          <span class="go">Open &rarr;</span>
        </a>
        <a class="card tile" href="/ui/">
          <h3>S3 storage</h3>
          <p>Buckets and access keys (Garage). S3 clients use port 3900; the keys and this page's admin token are in config.txt.</p>
          <span class="go">Open &rarr;</span>
        </a>
        <a class="card tile" href="/files/">
          <h3>S3 files</h3>
          <p>Browse, upload, download and share the files in the S3 storage.</p>
          <span class="go">Open &rarr;</span>
        </a>
        <a class="card tile" href="/portainer/">
          <h3>Portainer</h3>
          <p>Manage the appliance's containers, including the collectors.</p>
          <span class="go">Open &rarr;</span>
        </a>
        <a class="card tile" href="/goeucweb/">
          <h3>GO-EUC Web</h3>
          <p>GO-EUC web content container used by workloads.</p>
          <span class="go">Open &rarr;</span>
        </a>
        <a class="card tile" href="/config.txt">
          <h3>config.txt</h3>
          <p>Endpoints and credentials. Opens from the appliance's local subnet only.</p>
          <span class="go">View &rarr;</span>
        </a>
      </div>
    </section>

    <section id="setup">
      <h2>Setup</h2>
      <p class="lead">Work through these in order; each step builds on the one before. Steps 1 to 3 make the appliance reachable with a trusted certificate (Telegraf on test machines, Proxmox, and benchmarkle's runners and test VMs all use its public address); step 4 lets Claude design research on your GO-EUC Claude Team seat, and step 5 connects the appliance to <a href="https://github.com/GO-EUC/benchmarkle" target="_blank" rel="noopener">benchmarkle</a> for <a href="#testing">Testing</a>. Then set up where research runs: <a href="#clouds">Cloud Providers</a> and/or <a href="#onprem">On-Prem Providers</a>. Click a heading to fold a finished step.</p>
      <h3 class="subhead">Access</h3>
      <div class="grid wide">
      <div class="card step" id="hostnameCard">
        <h3><span class="step__no">1</span> Public host name <span id="hostnameBadge" class="badge">checking...</span></h3>
        <p>The name clients use to reach this appliance, for example a DNS name or a reverse proxy in front of it. It is used in the Telegraf downloads, the Proxmox Metric Server settings, Grafana's share and alert links, and as <code>INFLUX_URL</code> of your benchmarkle environment. Leave it empty to use the Let's Encrypt domain (once its certificate is active, step 3) or the IP address.</p>
        <form id="hostnameForm">
          <label for="publicHostname">Host name (optionally <code>:port</code>)</label>
          <input id="publicHostname" name="hostname" type="text" placeholder="goeuc.example.com">
          <button class="primary" type="submit">Save host name</button>
          <button id="hostnameClearBtn" type="button">Clear</button>
        </form>
        <div class="hint">Currently given to clients: <code id="hostnameBase">...</code>. Without a port, the appliance's web port is used (<code>:4443</code> on the alternative ports); add <code>:443</code> if a reverse proxy publishes it on 443. Telegraf already installed on Windows machines must get the new config.</div>
      </div>
      <div class="card step" id="portsCard">
        <h3><span class="step__no">2</span> Web ports <span id="portsBadge" class="badge">checking...</span></h3>
        <p>The ports this page, Grafana, Portainer and the InfluxDB API (<code>/influx</code>) are served on. Use the alternative ports when 80/443 are already in use, on this network or on your router's public address.</p>
        <label class="check"><input type="radio" name="portProfile" value="standard"> Standard: HTTP 80, HTTPS 443</label>
        <label class="check"><input type="radio" name="portProfile" value="alternative"> Alternative: HTTP 8080, HTTPS 4443</label>
        <button id="portsBtn" type="button">Apply ports</button>
        <div class="hint">The web server restarts and this page moves to the new address. Telegraf configs, <code>config.txt</code> and the Proxmox Metric Server settings follow automatically; Telegraf already installed on Windows machines must get the new config. Router port forwards must use the same ports (external 8080 and 4443 to the appliance's 8080 and 4443), and the appliance's public address becomes <code>https://&lt;name&gt;:4443/</code>. InfluxDB's own port 8086, Portainer 9443 and SSH 22 do not change.</div>
      </div>
      <div class="card step" id="certificates">
        <h3><span class="step__no">3</span> Certificates <span id="certBadge" class="badge">checking...</span></h3>
        <p>The appliance starts with a self-signed certificate. With a public DNS name pointing at it, a Let's Encrypt certificate can replace it; renewals then happen automatically. GitHub's runners and the test VMs only trust a real certificate (Let's Encrypt here, or one on your reverse proxy).</p>
        <form id="letsencryptForm">
          <label for="leDomain">Domain (public DNS)</label>
          <input id="leDomain" name="domain" type="text" placeholder="appliance.example.com" required>
          <label for="leEmail">Email</label>
          <input id="leEmail" name="email" type="email" placeholder="admin@example.com" required>
          <button id="saveLeBtn" class="primary" type="submit">Save and Request Certificate</button>
          <div class="hint">Saves the values into the appliance config, then immediately requests and applies the certificate.</div>
        </form>
        <p class="hint">Renew now: force a renewal check for the configured Let's Encrypt certificate.</p>
        <button id="renewLeBtn" type="button">Renew Let's Encrypt Certificate</button>
      </div>
      <div class="card step" id="subnetsCard">
        <h3>Internal networks <span id="subnetsBadge" class="badge">checking...</span></h3>
        <p>Networks the appliance trusts as internal. On them the appliance password works and <code>/config.txt</code> (every appliance password) answers without a login. <strong>From outside</strong> (a client on another network, a reverse proxy, port forwarding or the GO-EUC tunnel), only <em>Continue with Google</em> by a GO-EUC member gets in: this page, the Research Builder, Grafana (signed in as the Google address), Portainer and GO-EUC Web. Machines keep their own access: the InfluxDB API (tokens) and the Telegraf downloads. Requests through a reverse proxy never count as internal. Add your own other subnets here, so the password keeps working there.</p>
        <table class="kv" id="subnetsOwn"></table>
        <form id="subnetsForm">
          <label for="subnetsExtra">Trust another network</label>
          <input id="subnetsExtra" name="extra" type="text" placeholder="10.20.0.0/24" autocomplete="off" spellcheck="false">
          <p class="hint">For example a management LAN routed to the appliance, or your VPN (Tailscale: 100.64.0.0/10). Private ranges only; anyone on them can read every appliance password, so add only networks you trust.</p>
          <button class="primary" type="submit">Add network</button>
        </form>
      </div>
      <div class="card step" id="networkCard">
        <h3>Network <span id="netBadge" class="badge">checking...</span></h3>
        <p>The appliance's own address. It starts on DHCP; with a DHCP reservation for its MAC address it keeps the same address. A static address doesn't need the DHCP server.</p>
        <table class="kv" id="netNow" hidden></table>
        <form id="netForm">
          <label class="check"><input type="radio" name="netMode" value="dhcp" id="netModeDhcp"> DHCP</label>
          <label class="check"><input type="radio" name="netMode" value="static" id="netModeStatic"> Static address</label>
          <div id="netStatic" hidden>
            <label for="netAddress">Address with prefix</label>
            <input id="netAddress" type="text" placeholder="192.168.1.50/24" autocomplete="off" spellcheck="false">
            <label for="netGateway">Gateway</label>
            <input id="netGateway" type="text" placeholder="192.168.1.1" autocomplete="off" spellcheck="false">
            <label for="netDns">DNS servers</label>
            <input id="netDns" type="text" placeholder="192.168.1.1, 1.1.1.1" autocomplete="off" spellcheck="false">
          </div>
          <button class="primary" type="submit">Apply</button>
        </form>
        <p class="hint">Safe to try: unless you reach this page at the new address within 5 minutes (it confirms by itself once it loads there), the appliance goes back to its current settings. Telegraf configs and <code>config.txt</code> follow the new address; Telegraf already installed on Windows machines needs the new config, unless a public host name is set (step 1).</p>
        <p class="hint" id="netInfo"></p>
      </div>
      <div class="card step" id="tunnelCard">
        <h3>GO-EUC tunnel <span id="tunnelBadge" class="badge">checking...</span></h3>
        <p>Open this appliance from anywhere at <strong>https://&lt;your first name&gt;.go-euc.com</strong>: no public IP, port forwarding or certificate needed. Sign in with your GO-EUC Google account and GO-EUC's sign-in relay creates a Cloudflare Tunnel for you; the appliance only connects out, to Cloudflare.</p>
        <p class="hint" id="tunnelLinkLine" hidden>Address: <a id="tunnelLink" target="_blank" rel="noopener"></a></p>
        <table class="kv" id="tunnelNow" hidden></table>
        <form id="tunnelAccessForm" hidden>
          <label>Who can open it through the tunnel</label>
          <label class="check"><input type="radio" name="tunnelAccess" value="owner"> Only <span id="tunnelOwner">the person who set it up</span></label>
          <label class="check"><input type="radio" name="tunnelAccess" value="list"> The owner and these GO-EUC members</label>
          <div id="tunnelAllowPart" hidden>
            <input id="tunnelAllow" type="text" placeholder="alice@go-euc.com, bob@go-euc.com" autocomplete="off" spellcheck="false">
          </div>
          <label class="check"><input type="radio" name="tunnelAccess" value="members"> Every GO-EUC member</label>
          <button class="primary" type="submit">Save</button>
        </form>
        <p class="hint">Through the tunnel only <strong>Continue with Google</strong> by the people chosen above gets in (this page, the Research Builder, Grafana, Portainer, GO-EUC Web); the password works on the local network only. Machines keep their own access: the InfluxDB API with its token, and the Telegraf downloads. <code>config.txt</code> is never served through it. The address becomes the <a href="#hostnameCard">public host name</a>, so the Telegraf configs use it. One tunnel per member: setting one up on another appliance moves your address there.</p>
        <p class="hint" id="tunnelInfo"></p>
        <button id="tunnelStartBtn" class="primary" type="button">Set up with Google</button>
        <button id="tunnelRemoveBtn" type="button" hidden>Remove</button>
      </div>
      </div>

      <h3 class="subhead">Claude and GitHub</h3>
      <div class="grid wide">
        <div class="card step" id="claudeCard">
          <h3><span class="step__no">4</span> Claude (GO-EUC Team seat) <span id="claudeBadge" class="badge">checking...</span></h3>
          <p>With your own seat of GO-EUC's Claude Team plan, the Research Builder's <em>Ask Claude</em> runs Claude Code as an agent on the appliance: it reads benchmarkle's guides itself and checks its design with the builder's rules before you see it. It runs in a throwaway container that can only read the guides. Stored root-only, never in <code>config.txt</code>.</p>
          <ol class="hint">
            <li>On your own computer, with Claude Code signed in to your GO-EUC account: <code>claude setup-token</code></li>
            <li>Paste the token it prints (<code>sk-ant-oat...</code>, valid for a year) below. Saving needs a sign-in with <strong>Continue with Google</strong> (your GO-EUC account).</li>
          </ol>
          <form id="claudeForm">
            <label for="claudeToken">Claude token</label>
            <input id="claudeToken" name="token" type="password" autocomplete="off" placeholder="sk-ant-oat...">
            <button class="primary" type="submit">Save token</button>
            <button id="claudeClearBtn" type="button">Remove</button>
          </form>
          <details id="mcpDetails">
            <summary>Connect your own Claude Code to this appliance</summary>
            <p>Lets Claude Code on your computer hand Testing work to the appliance: design a research with the appliance's agent, check it, open the pull request, start and follow runs. Claude Code asks you before each step unless you allow it. Works on the appliance's own network only.</p>
            <form id="mcpForm">
              <label for="mcpName">Name of the new access token</label>
              <input id="mcpName" name="name" type="text" maxlength="60" placeholder="my laptop">
              <button class="primary" type="submit">Make a token</button>
            </form>
            <div id="mcpNew" hidden>
              <p>Run this on your computer (the token is shown only now):</p>
              <pre id="mcpCommand" class="cmd"></pre>
              <p class="hint">A self-signed certificate on the appliance: start Claude Code with <code>NODE_EXTRA_CA_CERTS</code> pointing at a copy of the appliance's certificate, or use its Let's Encrypt address.</p>
            </div>
            <ul id="mcpTokens" class="hint"></ul>
          </details>
        </div>
        <div class="card step" id="githubCard">
          <h3><span class="step__no">5</span> GitHub access <span id="githubBadge" class="badge">checking...</span> <span id="envBadge" class="badge">no environment</span></h3>
          <p>A token that lets the appliance create your environment and start workflows in <code id="bmRepo">GO-EUC/benchmarkle</code>. Stored root-only on the appliance.</p>
          <form id="githubForm">
            <label for="githubToken">Fine-grained personal access token</label>
            <input id="githubToken" name="token" type="password" autocomplete="off" placeholder="github_pat_...">
            <button class="primary" type="submit">Save token</button>
            <button id="githubClearBtn" type="button">Remove</button>
          </form>
          <details>
            <summary>Create the token</summary>
            <p><a href="https://github.com/settings/personal-access-tokens/new" target="_blank" rel="noopener">New fine-grained token</a>: resource owner <strong>GO-EUC</strong>, repository access <strong>Only select repositories &rarr; benchmarkle</strong>, and these repository permissions:</p>
            <table class="kv">
              <tr><td>Actions</td><td>Read and write (start runs)</td></tr>
              <tr><td>Administration</td><td>Read and write (create the environment; register the self-hosted runner)</td></tr>
              <tr><td>Contents</td><td>Read and write (research files; the Research Builder's branches)</td></tr>
              <tr><td>Environments</td><td>Read and write (environment secrets and variables)</td></tr>
              <tr><td>Pull requests</td><td>Read and write (the Research Builder opens and updates pull requests)</td></tr>
              <tr><td>Secrets / Variables</td><td>Read and write</td></tr>
            </table>
            <p class="hint">Your account needs admin on the repository. If the organisation reviews fine-grained tokens, an owner approves it first.</p>
          </details>
          <h4>Your environment</h4>
          <p>Creates the GitHub environment named after you, with this appliance's InfluxDB address (<code id="bmInfluxUrl">...</code>, from step 1) and a token for its Tests, Performance and OBUX buckets, and with a key to upload files to its S3 storage. Run it again after changing the public host name.</p>
          <form id="envForm">
            <label for="bmName">Your full name</label>
            <input id="bmName" name="name" type="text" placeholder="Jane Doe">
            <label for="bmObuxEmail">OBUX contact email</label>
            <input id="bmObuxEmail" name="obux_email" type="email" placeholder="you@example.com" required>
            <p class="hint">Required: OBUX doesn't run without one (it quits within seconds). Signed in with Google, your Google address is filled in.</p>
            <button class="primary" type="submit">Set up environment</button>
          </form>
          <div class="hint" id="envInfo"></div>
          <div class="runner-box" id="runnerBox">
            <h4>Self-hosted runner <span id="runnerBadge" class="badge">checking...</span></h4>
            <p class="hint">Runs your on-prem jobs (Nutanix CE image builds, researches and cleanup) on this appliance: a GitHub Actions runner in a container, registered to the repository as <code id="runnerName">go-euc-&lt;environment&gt;</code> with the label <code id="runnerLabel">benchmarkle-&lt;environment&gt;</code>. <span id="runnerCloudNote">Cloud research doesn't need it.</span> The first start builds the runner image (a few minutes).</p>
            <p class="hint" id="runnerInfo" hidden></p>
            <button id="runnerSetupBtn" class="primary small" type="button">Start runner</button>
            <button id="runnerRemoveBtn" class="small" type="button" hidden>Remove runner</button>
          </div>
        </div>
      </div>

    </section>

    <section id="clouds">
      <h2>Cloud Providers</h2>
      <p class="lead">A research runs in one cloud: Azure, AWS EC2 (<code>"cloud": "aws"</code> in the research file) or Google Cloud (<code>"cloud": "gcp"</code>). Set up the ones you test in: each signs in here, runs benchmarkle's <code>Setup.ps1</code> and writes its own variables into your environment from <a href="#setup">Setup</a> step 5. Click a heading to fold a card.</p>
      <div class="grid wide clouds">
        <div class="card step" id="azureCard">
          <h3>Azure <span id="azureBadge" class="badge">checking...</span></h3>
          <p>Signs in to Azure here, then runs benchmarkle's <code>scripts/azure/Setup.ps1</code>: Terraform state storage, a managed identity that GitHub uses for your runs, its roles, and the Azure variables of your environment. Needs Owner (or User Access Administrator) on the subscription.</p>
          <p class="hint doc-links">Documentation: <a data-doc="docs/azure/README.md" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/azure/README.md" target="_blank" rel="noopener">benchmarkle on Azure</a> &middot; <a data-doc="docs/azure/README.md#setup" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/azure/README.md#setup" target="_blank" rel="noopener">Setup</a> &middot; <a data-doc="docs/azure/README.md#settings-reference" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/azure/README.md#settings-reference" target="_blank" rel="noopener">Settings</a> &middot; <a data-doc="docs/azure/README.md#troubleshooting" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/azure/README.md#troubleshooting" target="_blank" rel="noopener">Troubleshooting</a></p>
          <div class="hint warn" id="azureNeeds" hidden></div>
          <div id="azureSignIn">
            <label for="azTenant">Tenant (optional: ID or domain)</label>
            <input id="azTenant" type="text" placeholder="contoso.onmicrosoft.com">
            <button id="azLoginBtn" type="button">Sign in to Azure</button>
            <button id="azCancelBtn" type="button">Cancel</button>
            <button id="azSignOutBtn" type="button" hidden title="Removes the appliance's sign-in. It is only needed for Setup.ps1 and the Research Builder's check, so signing out after setup keeps nothing on the appliance that could be used in this cloud.">Sign out</button>
          </div>
          <div id="azDevice" class="hint" hidden></div>
          <div id="azureSetup" hidden>
            <label for="azSubscription">Subscription</label>
            <select id="azSubscription"></select>
            <label for="azLocation">Region for the state storage and identity</label>
            <input id="azLocation" type="text" value="westeurope">
            <button id="azSetupBtn" class="primary" type="button">Run Setup.ps1</button>
          </div>
          <p class="hint">The sign-in and the <code>Setup.ps1</code> output appear in Activity.</p>
        </div>
        <div class="card step" id="awsCard">
          <h3>AWS <span id="awsBadge" class="badge">checking...</span></h3>
          <p>Signs in to AWS here (<code>aws login</code>: you finish the sign-in in a browser on any device), then runs benchmarkle's <code>scripts/aws/Setup.ps1</code>: an S3 bucket for the Terraform state, GitHub's OIDC identity provider, an IAM role that only your environment can assume, and the AWS variables of your environment. Needs rights to create IAM roles, an S3 bucket and an OIDC provider in the account.</p>
          <p class="hint doc-links">Documentation: <a data-doc="docs/aws/README.md" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/aws/README.md" target="_blank" rel="noopener">benchmarkle on AWS</a> &middot; <a data-doc="docs/aws/README.md#setup" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/aws/README.md#setup" target="_blank" rel="noopener">Setup</a> &middot; <a data-doc="docs/aws/README.md#settings-reference" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/aws/README.md#settings-reference" target="_blank" rel="noopener">Settings</a> &middot; <a data-doc="docs/aws/README.md#troubleshooting" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/aws/README.md#troubleshooting" target="_blank" rel="noopener">Troubleshooting</a></p>
          <div class="hint warn" id="awsNeeds" hidden></div>
          <div id="awsSignIn">
            <label for="awsRegion">Region</label>
            <input id="awsRegion" type="text" list="awsRegionList" value="eu-central-1" autocomplete="off">
            <datalist id="awsRegionList"></datalist>
            <button id="awsLoginBtn" type="button">Sign in to AWS</button>
            <button id="awsCancelBtn" type="button">Cancel</button>
            <button id="awsSignOutBtn" type="button" hidden title="Removes the appliance's sign-in. It is only needed for Setup.ps1 and the Research Builder's check, so signing out after setup keeps nothing on the appliance that could be used in this cloud.">Sign out</button>
          </div>
          <div id="awsCodeBox" hidden>
            <div class="hint" id="awsSignInLink"></div>
            <form id="awsCodeForm">
              <label for="awsCode">Authorization code from the browser</label>
              <input id="awsCode" name="code" type="text" autocomplete="off" spellcheck="false">
              <button class="primary" type="submit">Send code</button>
            </form>
          </div>
          <div id="awsSetup" hidden>
            <label for="awsSetupRegion">Region for the state bucket (<code>AWS_REGION</code>)</label>
            <input id="awsSetupRegion" type="text" list="awsRegionList" value="eu-central-1" autocomplete="off">
            <label for="awsResearchRegions">Other regions you run research in (optional, comma separated)</label>
            <input id="awsResearchRegions" type="text" placeholder="eu-west-1,eu-north-1" autocomplete="off">
            <button id="awsSetupBtn" class="primary" type="button">Run Setup.ps1</button>
          </div>
          <p class="hint">The sign-in and the <code>Setup.ps1</code> output appear in Activity. The AWS sign-in stays root-only on the appliance.</p>
        </div>
        <div class="card step" id="gcpCard">
          <h3>Google Cloud <span id="gcpBadge" class="badge">checking...</span></h3>
          <p>Signs in to Google Cloud here (<code>gcloud auth login</code>: you finish the sign-in in a browser on any device), then runs benchmarkle's <code>scripts/gcp/Setup.ps1</code>: a dedicated project for the research (created when it doesn't exist, with billing linked), a bucket for the Terraform state, a workload identity pool for GitHub, a service account for your environment, and the GCP variables of your environment. Needs the right to create a project (or Owner on the existing one) and a billing account you may link.</p>
          <p class="hint doc-links" id="gcpDocLinks">Documentation: <a data-doc="docs/gcp/README.md" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/gcp/README.md" target="_blank" rel="noopener">benchmarkle on Google Cloud</a> &middot; <a data-doc="docs/gcp/README.md#setup" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/gcp/README.md#setup" target="_blank" rel="noopener">Setup</a> &middot; <a data-doc="docs/gcp/README.md#settings-reference" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/gcp/README.md#settings-reference" target="_blank" rel="noopener">Settings</a> &middot; <a data-doc="docs/gcp/README.md#troubleshooting" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/gcp/README.md#troubleshooting" target="_blank" rel="noopener">Troubleshooting</a></p>
          <div class="hint warn" id="gcpNeeds" hidden></div>
          <fieldset class="bare" id="gcpControls">
            <div id="gcpSignIn">
              <button id="gcpLoginBtn" type="button">Sign in to Google Cloud</button>
              <button id="gcpCancelBtn" type="button">Cancel</button>
              <button id="gcpSignOutBtn" type="button" hidden title="Removes the appliance's sign-in. It is only needed for Setup.ps1 and the Research Builder's check, so signing out after setup keeps nothing on the appliance that could be used in this cloud.">Sign out</button>
            </div>
            <div id="gcpCodeBox" hidden>
              <div class="hint" id="gcpSignInLink"></div>
              <form id="gcpCodeForm">
                <label for="gcpCode">Verification code from the browser</label>
                <input id="gcpCode" name="code" type="text" autocomplete="off" spellcheck="false">
                <button class="primary" type="submit">Send code</button>
              </form>
            </div>
            <div id="gcpSetup" hidden>
              <label for="gcpRegion">Location of the state bucket</label>
              <input id="gcpRegion" type="text" list="gcpRegionList" value="europe-west4" autocomplete="off">
              <datalist id="gcpRegionList"></datalist>
              <label for="gcpProject">Project id (optional; default: one project per repository, created when missing)</label>
              <input id="gcpProject" type="text" placeholder="go-benchmarkle-..." autocomplete="off" spellcheck="false">
              <label for="gcpBilling">Billing account (a new project is linked to it)</label>
              <div class="billing-row">
                <select id="gcpBilling">
                  <option value="">Automatic</option>
                </select>
                <button id="gcpBillingRefresh" class="small" type="button" title="Look up your billing accounts again">Refresh</button>
              </div>
              <div class="hint" id="gcpBillingNote"></div>
              <details id="gcpBillingHelp" class="billing-help">
                <summary>Need a billing account?</summary>
                <p class="hint">A new research project must be linked to an open billing account before it can create VMs; Setup.ps1 links it for you. With one open account it is picked automatically, with several pick one above, and with none create one first:</p>
                <ol class="hint">
                  <li>Open <a href="https://console.cloud.google.com/billing/create" target="_blank" rel="noopener">Google Cloud Console &gt; Billing &gt; Create account</a>, signed in as <strong id="gcpBillingUser">the Google account you signed in with here</strong>.</li>
                  <li>Enter the payment details and finish; the account must show as <em>Active</em> on the <a href="https://console.cloud.google.com/billing" target="_blank" rel="noopener">Billing accounts</a> page.</li>
                  <li>Using someone else's billing account (e.g. your company's)? Ask its administrator to give your Google account the <em>Billing Account User</em> role on it.</li>
                  <li>Come back here, press <strong>Refresh</strong> above, choose the account and press <strong>Run Setup.ps1</strong> again. Running it again is safe: what it already created is reused.</li>
                </ol>
              </details>
              <button id="gcpSetupBtn" class="primary" type="button">Run Setup.ps1</button>
            </div>
          </fieldset>
          <p class="hint">The sign-in and the <code>Setup.ps1</code> output appear in Activity. The Google Cloud sign-in stays root-only on the appliance.</p>
        </div>
      </div>
    </section>

    <section id="onprem">
      <h2>On-Prem Providers</h2>
      <p class="lead">A research can also run on your own hypervisor: Nutanix CE (with Prism Central), VMware vSphere (with vCenter) or Proxmox VE. <a href="https://github.com/GO-EUC/benchmarkle" target="_blank" rel="noopener">benchmarkle</a> builds the Windows images itself, from the installation ISOs on this appliance: Prism Central downloads them (with the Nutanix VirtIO drivers); on vSphere this appliance's runner uploads them to the datastore; Proxmox VE nodes download them. The jobs run on this appliance's self-hosted runner. Click a heading to fold a card.</p>
      <div class="grid wide">
      <div class="card step span" id="isoCard">
        <h3>Installation ISOs <span id="isoBadge" class="badge">checking...</span></h3>
        <p>Use English (en-US) Windows media. <strong>Download evaluation</strong> fetches Microsoft's evaluation ISO, which needs no product key, and <strong>Download from Nutanix</strong> the Nutanix VirtIO drivers; or paste a link to an ISO, or upload one from this computer. They are stored as <code>windows_server_2022.iso</code>, <code>windows_server_2025.iso</code>, <code>windows_11.iso</code> and <code>nutanix_virtio.iso</code>, and the appliance checks their sources for newer files.</p>
        <p class="hint">Served by the appliance's own ISO server at <a id="isoBase" href="#" target="_blank" rel="noopener">port 8090</a>: plain HTTP outside the web login (Prism Central can't log in), read-only, and only to local-network (private) addresses. Give Prism Central the versioned URL shown for each ISO: it changes with every update, so Prism downloads the new file instead of reusing the old one.</p>
        <div class="hint warn" id="isoServerWarn" hidden></div>
        <div id="isoList"></div>
        <div class="iso-foot">
          <span class="hint" id="isoInfo"></span>
          <button id="isoCheckBtn" class="small" type="button">Check for updates</button>
          <button id="isoUpdateAllBtn" class="small primary" type="button" hidden>Update all</button>
        </div>
      </div>

      </div>

      <h3 class="subhead">Hypervisor connections</h3>
      <div class="grid wide">
      <div class="card step" id="nutanixCard">
        <h3>Nutanix CE <span id="ntxBadge" class="badge">checking...</span></h3>
        <p>Connects your Prism Central to your benchmarkle environment. The wizard reads the clusters, subnets, storage containers and ISOs from Prism Central for you to pick from; benchmarkle's <code>scripts/nutanix/Setup.ps1</code> then checks everything and writes the Nutanix settings (variables and secrets) into your environment. The jobs run on this appliance's self-hosted runner (<a href="#githubCard">Setup step 5</a>). Needs Prism Central (pc.2024.3 recommended) with the Community Edition cluster registered.</p>
        <p class="hint doc-links">Documentation: <a data-doc="docs/nutanix/README.md" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/nutanix/README.md" target="_blank" rel="noopener">benchmarkle on Nutanix</a> &middot; <a data-doc="docs/appliance-on-prem-requirements.md" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/appliance-on-prem-requirements.md" target="_blank" rel="noopener">What the appliance provides</a></p>
        <div class="hint warn" id="ntxNeeds" hidden></div>
        <table class="kv" id="ntxSummary" hidden></table>
        <p class="hint" id="ntxRunner" hidden></p>
        <div class="iso__actions">
          <button id="ntxWizardBtn" class="primary" type="button">Set up Nutanix CE</button>
          <button id="ntxRemoveBtn" type="button" hidden>Remove</button>
        </div>
        <div class="collector monitor" data-collector="nutanix" data-label="Nutanix Prism Element">
          <h4>Monitoring <span class="badge" data-role="badge">loading</span></h4>
          <p class="hint">A Telegraf collector on this appliance writes the cluster's host metrics from <b>Prism Element</b> to the Performance bucket (Grafana's Nutanix dashboards). <em>Set up Nutanix CE</em> starts it with the setup account and the cluster's address from Prism Central; when Prism Element has other users, enter one here. Also works without benchmarkle.</p>
          <p class="hint" data-role="status">Loading status...</p>
          <details>
            <summary>Monitoring settings</summary>
            <form>
              <label for="nutanixAddress">Prism Element address (cluster virtual IP)</label>
              <input id="nutanixAddress" name="address" type="text" placeholder="ntnx-cluster.lab.local or 10.0.0.5:9440" required>
              <label for="nutanixUsername">Prism Element username</label>
              <input id="nutanixUsername" name="username" type="text" placeholder="monitoring" autocomplete="off" required>
              <label for="nutanixPassword">Prism Element password</label>
              <input id="nutanixPassword" name="password" type="password" autocomplete="new-password">
              <label class="check"><input name="verify_tls" type="checkbox"> Verify the Prism Element TLS certificate</label>
              <button class="primary" type="submit">Save and Start</button>
              <button type="button" data-role="stop">Stop</button>
              <div class="hint">Connects to <b>Prism Element</b> on the cluster (its virtual IP or name), <b>not Prism Central</b>: host metrics come from the Prism Element v2.0 API (<code>/api/nutanix/v2.0/hosts/</code>) every 5 s, one series per host. For several clusters, each needs its own Prism Element address. Port 9440 is used when none is given. A read-only Prism Element account (Viewer role) is enough.</div>
            </form>
          </details>

        </div>
      </div>
      <div class="card step" id="vsphereCard">
        <h3>VMware vSphere <span id="vsBadge" class="badge">checking...</span></h3>
        <p>Connects your vCenter to your benchmarkle environment. The wizard reads the datacenters, ESXi hosts, datastores and port groups from vCenter for you to pick from; benchmarkle's <code>scripts/vsphere/Setup.ps1</code> then checks everything (including the account's privileges) and writes the vSphere settings (variables and secrets) into your environment. The jobs run on this appliance's self-hosted runner (<a href="#githubCard">Setup step 5</a>). Needs vCenter Server 7.0 Update 2 or newer.</p>
        <p class="hint doc-links">Documentation: <a data-doc="docs/vsphere/README.md" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/vsphere/README.md" target="_blank" rel="noopener">benchmarkle on vSphere</a> &middot; <a data-doc="docs/vsphere/README.md#privileges-for-a-dedicated-role" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/vsphere/README.md#privileges-for-a-dedicated-role" target="_blank" rel="noopener">Privileges for a dedicated account</a></p>
        <div class="hint warn" id="vsNeeds" hidden></div>
        <table class="kv" id="vsSummary" hidden></table>
        <p class="hint" id="vsRunner" hidden></p>
        <div class="iso__actions">
          <button id="vsWizardBtn" class="primary" type="button">Set up VMware vSphere</button>
          <button id="vsRemoveBtn" type="button" hidden>Remove</button>
        </div>
        <div class="collector monitor" data-collector="vsphere" data-label="VMware vSphere">
          <h4>Monitoring <span class="badge" data-role="badge">loading</span></h4>
          <p class="hint">A Telegraf collector on this appliance writes vCenter's VM, host, cluster and datastore metrics to the Performance bucket (Grafana's vSphere dashboards). <em>Set up VMware vSphere</em> starts it with the setup account; change it or stop it here, or use it without benchmarkle.</p>
          <p class="hint" data-role="status">Loading status...</p>
          <details>
            <summary>Monitoring settings</summary>
            <form>
              <label for="vsphereAddress">vCenter address</label>
              <input id="vsphereAddress" name="address" type="text" placeholder="vcenter.lab.local" required>
              <label for="vsphereUsername">Username</label>
              <input id="vsphereUsername" name="username" type="text" placeholder="svc-telegraf@vsphere.local" autocomplete="off" required>
              <label for="vspherePassword">Password</label>
              <input id="vspherePassword" name="password" type="password" autocomplete="new-password">
              <label class="check"><input name="verify_tls" type="checkbox"> Verify the vCenter TLS certificate</label>
              <button class="primary" type="submit">Save and Start</button>
              <button type="button" data-role="stop">Stop</button>
              <div class="hint">VM and host metrics every 20 s; cluster, datastore and datacenter metrics every 5 minutes. A read-only vCenter account is enough.</div>
            </form>
          </details>

        </div>
      </div>
      <div class="card step" id="proxmoxCard">
        <h3>Proxmox VE <span id="pveBadge" class="badge">checking...</span></h3>
        <p>Connects your Proxmox VE cluster to your benchmarkle environment. The wizard reads the nodes, storages and bridges for you to pick from; benchmarkle's <code>scripts/proxmox/Setup.ps1</code> then makes its own user, role and API token with the root login (used once), checks everything, has the node download the ISOs, and writes the Proxmox VE settings into your environment. The jobs run on this appliance's self-hosted runner (<a href="#githubCard">Setup step 5</a>).</p>
        <p class="hint doc-links">Documentation: <a data-doc="docs/proxmox/README.md" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/proxmox/README.md" target="_blank" rel="noopener">benchmarkle on Proxmox VE</a></p>
        <div class="hint warn" id="pveNeeds" hidden></div>
        <table class="kv" id="pveSummary" hidden></table>
        <p class="hint" id="pveRunner" hidden></p>
        <div class="iso__actions">
          <button id="pveWizardBtn" class="primary" type="button">Set up Proxmox VE</button>
          <button id="pveRemoveBtn" type="button" hidden>Remove</button>
        </div>
        <div class="collector monitor" data-collector="proxmox" data-label="Proxmox VE">
          <h4>Monitoring <span class="badge" data-role="badge">loading</span></h4>
          <p class="hint">A Telegraf collector on this appliance writes the nodes', VMs' and containers' metrics to the Performance bucket (Grafana's Proxmox dashboards).</p>
          <p class="hint" data-role="status">Loading status...</p>
          <details>
            <summary>Monitoring settings</summary>
            <form>
              <label for="proxmoxAddress">Proxmox address</label>
              <input id="proxmoxAddress" name="address" type="text" placeholder="pve.lab.local or 10.0.0.6:8006" required>
              <label for="proxmoxUsername">API token ID</label>
              <input id="proxmoxUsername" name="username" type="text" placeholder="telegraf@pve!monitoring" autocomplete="off" required>
              <label for="proxmoxPassword">API token secret</label>
              <input id="proxmoxPassword" name="password" type="password" autocomplete="new-password">
              <label class="check"><input name="verify_tls" type="checkbox"> Verify the Proxmox TLS certificate</label>
              <button class="primary" type="submit">Save and Start</button>
              <button type="button" data-role="stop">Stop</button>
              <div class="hint">Every node in the cluster is found automatically (save again or run a full update after adding nodes). Collects per-VM/LXC stats, node status, 1-minute node history (network, pressure stalls), cluster resources including storage, and quorum. Port 8006 is used when none is given. Create a read-only token on any node with:</div>
              <pre class="cmd">pveum user add telegraf@pve
  pveum acl modify / -role PVEAuditor -user telegraf@pve
  pveum user token add telegraf@pve monitoring -privsep 1
  pveum acl modify / -role PVEAuditor -token 'telegraf@pve!monitoring'</pre>
            </form>
          </details>

          <details>
            <summary>Also push Proxmox's own metrics (Metric Server)</summary>
            <p class="hint">Proxmox VE can send its built-in metrics straight to this appliance, alongside the collector. They are stored in the separate <b>Proxmox</b> bucket. In Proxmox: Datacenter &rarr; Metric Server &rarr; Add &rarr; InfluxDB, with:</p>
            <table class="kv" id="proxmoxPushTable"></table>
            <p class="hint">Or run this on any Proxmox node:</p>
            <pre class="cmd" id="proxmoxPushCmd">Loading...</pre>
          </details>
        </div>
      </div>
      </div>
    </section>

    <section id="testing">
      <h2>Testing</h2>
      <p class="lead">Run GO-EUC research with <a href="https://github.com/GO-EUC/benchmarkle" target="_blank" rel="noopener">benchmarkle</a>: short-lived Windows VMs in your Azure subscription, AWS account or Google Cloud project, or on your own Nutanix CE, VMware vSphere or Proxmox VE, run the OBUX benchmark, and the results land in this appliance's InfluxDB. GitHub Actions does the work; this appliance starts the runs. Do the <a href="#setup">Setup</a> steps first. <span id="bmTools"></span></p>
      <div class="card" id="runCard">
        <h3>Run a research</h3>
        <div class="run-cols">
          <div>
            <p>Starts the Research workflow in your environment. Every scenario is deployed, benchmarked and destroyed; results appear in Grafana. <strong>A real run creates VMs in the research's cloud and costs money.</strong></p>
            <p class="hint" id="bmDocs">Writing a research of your own (a file in the repository's <code>research/</code> folder):
              <a data-doc="docs/README.md" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/README.md" target="_blank" rel="noopener">Documentation</a> &middot;
              <a data-doc="docs/designing-a-research.md" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/designing-a-research.md" target="_blank" rel="noopener">Designing a research</a> &middot;
              test scenario catalogues (an example of every test type) for
              <a data-doc="docs/azure/test-scenario-catalogue.md" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/azure/test-scenario-catalogue.md" target="_blank" rel="noopener">Azure</a><span id="bmAwsSep">,</span>
              <a data-doc="docs/aws/test-scenario-catalogue.md" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/aws/test-scenario-catalogue.md" target="_blank" rel="noopener">AWS</a><span id="bmGcpDoc" hidden> and
              <a data-doc="docs/gcp/test-scenario-catalogue.md" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/gcp/test-scenario-catalogue.md" target="_blank" rel="noopener">Google Cloud</a></span> &middot;
              <a data-doc="docs/framework-limits.md" href="https://github.com/GO-EUC/benchmarkle/blob/main/docs/framework-limits.md" target="_blank" rel="noopener">Framework limits</a></p>
            <button id="bmBuilderBtn" type="button">Design a research&hellip;</button>
            <p class="hint">Opens the Research Builder: a guided design based on these guides, checked against the research's cloud, submitted as a pull request for a maintainer to approve.</p>
            <label class="check"><input type="radio" name="bmSource" value="file" checked> A research file in the repository</label>
            <label class="check"><input type="radio" name="bmSource" value="json"> A JSON of your own, without a pull request</label>
            <div id="bmFileBox">
              <label for="bmResearch">Research</label>
              <select id="bmResearch"><option value="">(add GitHub access first: Setup step 5)</option></select>
              <div class="hint" id="bmResearchInfo"></div>
            </div>
            <div id="bmJsonBox" hidden>
              <label for="bmJson">Research JSON (same format as a file in <code>research/</code>)</label>
              <textarea id="bmJson" rows="10" spellcheck="false" autocomplete="off" placeholder="Paste the whole JSON here, or pick a file below" style="font-family:monospace;font-size:13px"></textarea>
              <input type="file" id="bmJsonFile" accept=".json,application/json" aria-label="Pick a local .json file">
              <div class="hint" id="bmJsonInfo" style="white-space:pre-line"></div>
              <p class="hint"><strong>No passwords, tokens or other secrets:</strong> everyone who can read the benchmarkle repository can read this JSON in the run. A direct run skips the maintainer's review that a pull request gives; to add a research to the repository, use <em>Design a research</em>.</p>
            </div>
            <div class="hint" id="bmReadyInfo" style="color:#f0b429"></div>
            <label class="check"><input type="checkbox" id="bmValidateOnly" checked> Validate only (no cloud resources, no cost)</label>
            <label class="check"><input type="checkbox" id="bmAnalyse" checked> Analyse afterwards</label>
            <button id="bmRunBtn" class="primary" type="button">Start</button>
          </div>
          <div>
            <details open>
              <summary>Recent runs <a href="#" id="bmRunsRefresh" style="font-weight:500;margin-left:8px">refresh</a></summary>
              <table class="kv" id="bmRuns"></table>
            </details>
            <details open id="bmPrsBox" hidden>
              <summary>Your research pull requests</summary>
              <p class="hint">A new or changed research needs a maintainer's approval; once merged it appears in the list above.</p>
              <table class="kv" id="bmPrs"></table>
            </details>
          </div>
        </div>
      </div>
    </section>

    <section id="telegraf">
      <h2>Telegraf for Windows</h2>
      <p class="lead">Telegraf package and ready-made configs (pre-filled with this appliance's InfluxDB address and a write-only token) for Windows machines under test.</p>
      <div class="grid wide">
        <div class="card">
          <h3>Downloads</h3>
          <p><a href="/telegraf/">Browse /telegraf/</a>: Telegraf package, <code>telegraf.exe</code>, <code>telegraf.conf</code>, <code>telegraf_vsphere.conf</code>, <code>telegraf_nutanix.conf</code>, <code>telegraf_proxmox.conf</code></p>
          <p><a href="/telegraf/WINDOWS_INSTALL.html">Windows install guide</a></p>
        </div>
        <div class="card">
          <h3>Telegraf package</h3>
          <p>Download the latest Telegraf Windows x64 release into <code>/telegraf/</code>.</p>
          <button id="refreshBtn" type="button">Fetch latest Telegraf package</button>
        </div>
      </div>
    </section>

    <section id="maintenance">
      <h2>Maintenance</h2>
      <div class="grid wide">
      <div class="card">
        <h3>Full appliance update</h3>
        <p>Updates Ubuntu packages, updates the containers (see <em>Containers</em>: a restore point first, and a rollback when one doesn't come back), reloads the dashboard bundle, refreshes the Telegraf package and configs, and updates the local-subnet access list. This can take a while.</p>
        <button id="fullUpdateBtn" type="button">Run Full Appliance Update</button>
      </div>
      <div class="card" id="releaseCard">
        <h3>Appliance release <span id="relBadge" class="badge">checking...</span></h3>
        <p>The appliance's own scripts and pages come with its release. When GitHub has a newer one, <em>Update appliance</em> runs the full update and then installs the new release's scripts and pages in place, restarting the appliance's services (a restore point is made and every replaced file is backed up first; the files are put back if a step fails). The page also shows a notice when benchmarkle supports something this appliance doesn't know yet.</p>
        <table class="kv" id="relSummary" hidden></table>
        <div class="iso__actions">
          <button id="relUpdateBtn" class="primary" type="button" hidden>Update appliance</button>
          <button id="relCheckBtn" type="button">Check now</button>
          <a id="relNotes" href="#" target="_blank" rel="noopener" hidden>Release notes</a>
        </div>
      </div>
      <div class="card" id="scheduleCard">
        <h3>Scheduled updates <span id="schedBadge" class="badge">checking...</span></h3>
        <p>Runs the full appliance update (Ubuntu packages, containers, dashboards, Telegraf) in a maintenance window, and restarts the appliance when an OS update needs it. A window is skipped while this appliance's runner is running a research job. New appliance releases are not installed by the schedule: use <em>Appliance release</em>.</p>
        <form id="schedForm">
          <label class="check"><input id="schedEnabled" type="checkbox"> Update on a schedule</label>
          <label for="schedFreq">Repeat</label>
          <select id="schedFreq"><option value="daily">Daily</option><option value="weekly">Weekly</option><option value="monthly">Monthly</option></select>
          <div id="schedWeekdayRow" hidden>
            <label for="schedWeekday">Day</label>
            <select id="schedWeekday"><option value="mon">Monday</option><option value="tue">Tuesday</option><option value="wed">Wednesday</option><option value="thu">Thursday</option><option value="fri">Friday</option><option value="sat">Saturday</option><option value="sun">Sunday</option></select>
          </div>
          <div id="schedMonthdayRow" hidden>
            <label for="schedMonthday">Day of the month (1-28)</label>
            <input id="schedMonthday" type="number" min="1" max="28" value="1">
          </div>
          <label for="schedStart">Window</label>
          <div class="row-buttons"><input id="schedStart" type="time" value="02:00"> to <input id="schedEnd" type="time" value="04:00"></div>
          <p class="hint" id="schedTz"></p>
          <label class="check"><input id="schedReboot" type="checkbox" checked> Restart when an OS update needs it (only inside the window)</label>
          <button class="primary" type="submit">Save schedule</button>
        </form>
        <table class="kv" id="schedSummary" hidden></table>
      </div>
      <div class="card span" id="scanCard">
        <h3>Security scan <span id="scanBadge" class="badge">checking...</span></h3>
        <p>Trivy checks the images of the running containers (InfluxDB, Grafana, nginx, Portainer, GO-EUC Web, the Telegraf collectors, the tunnel, the runner) for known vulnerabilities: every day, and when you ask. It only reports, it never changes a container. <em>Containers</em> brings the fixes: each image follows the newest release of its line, so a finding with a fix usually goes away with the next container update.</p>
        <table class="kv" id="scanSummary" hidden></table>
        <table class="scan" id="scanTable" hidden>
          <thead><tr><th>Image</th><th>Containers</th><th>Critical</th><th>High</th><th>Medium + low</th><th>Base OS</th></tr></thead>
          <tbody></tbody>
        </table>
        <div class="scan-findings" id="scanFindings"></div>
        <label class="check"><input id="scanEnabled" type="checkbox"> Scan every day (a random moment between 03:00 and 06:00)</label>
        <div class="iso__actions">
          <button id="scanBtn" type="button">Scan now</button>
        </div>
      </div>
      <div class="card span" id="ctrCard">
        <h3>Containers <span id="ctrBadge" class="badge">checking...</span></h3>
        <p>Each container image follows a line: the newest release within a version the appliance is made for (InfluxDB stays on 2.x, Grafana on 13.x, Telegraf on 1.x; nginx and Telegraf on Alpine), so updates bring security fixes without waiting for an appliance release. An update first makes a restore point, then updates one container at a time and waits until it is healthy. A container that doesn't come back goes back to its previous image and data, and that version is skipped until a newer one comes out. The full appliance update and the schedule run it too.</p>
        <table class="kv" id="ctrSummary" hidden></table>
        <table class="scan" id="ctrTable" hidden>
          <thead><tr><th>Container</th><th>Follows</th><th>Runs</th><th>State</th><th>Update</th></tr></thead>
          <tbody></tbody>
        </table>
        <div class="iso__actions">
          <button id="ctrUpdateBtn" class="primary" type="button">Update containers</button>
          <button id="ctrCheckBtn" type="button">Check for updates</button>
        </div>
      </div>
      <div class="card span" id="bkCard">
        <h3>Backups <span id="bkBadge" class="badge">checking...</span></h3>
        <p>A <strong>restore point</strong> holds the InfluxDB, Grafana and Portainer data (not the S3 storage's objects) and the container versions of one moment. One is made before every container update and appliance release (the newest 5 of those are kept), and whenever you make one. Restoring it puts the data and versions back exactly as they were, on this appliance. An <strong>export</strong> is for moving to a new appliance: upload it there and import it. <strong>Appliance files</strong> are the scripts and pages an appliance release replaced. A backup holds the appliance's data and passwords: downloads are logged, keep the file private.</p>
        <table class="kv" id="bkSummary" hidden></table>
        <table class="scan" id="bkTable" hidden>
          <thead><tr><th>Made</th><th>Kind</th><th>Holds</th><th>Size</th><th></th></tr></thead>
          <tbody></tbody>
        </table>
        <div class="iso__actions">
          <button id="bkCreateBtn" class="primary" type="button">Make a restore point</button>
          <button id="bkExportBtn" type="button">Export for a new appliance</button>
          <button id="bkUploadBtn" type="button">Upload a backup</button>
          <input id="bkFile" type="file" accept=".tar,.gz,.tgz" hidden>
        </div>
      </div>
      </div>
    </section>

    </div>
    <aside id="activity" aria-live="polite">
      <div class="act-head">
        <button id="activityToggle" class="fold-btn" type="button" aria-expanded="true" aria-controls="activityLog" title="Fold the Activity panel"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/></svg></button>
        <h2>Activity</h2>
        <span id="activityBadge" class="badge">idle</span>
        <button id="activityClear" class="small" type="button" title="Remove finished entries">Clear</button>
      </div>
      <div class="act-tabs" role="tablist" aria-label="Show">
        <button type="button" role="tab" data-tab="all" aria-selected="true">All <span data-n="all"></span></button>
        <button type="button" role="tab" data-tab="running" aria-selected="false">Running <span data-n="running"></span></button>
        <button type="button" role="tab" data-tab="complete" aria-selected="false">Complete <span data-n="complete"></span></button>
      </div>
      <p id="activityEmpty" class="hint">What you do on this page appears here with its progress and output, newest first. Click an entry to fold its output.</p>
      <p id="activityTabEmpty" class="hint" hidden></p>
      <div id="activityLog"></div>
    </aside>
  </main>
  <dialog id="vsWizard" class="wizard" aria-labelledby="vsTitle">
    <div class="wizard__head">
      <h2 id="vsTitle">Set up VMware vSphere</h2>
      <button id="vsClose" class="small" type="button">Close</button>
    </div>
    <ol class="wizard__steps">
      <li data-step="1">1 Connect</li><li data-step="2">2 Placement</li><li data-step="3">3 ISOs</li><li data-step="4">4 Check &amp; save</li>
    </ol>
    <div class="wizard__body">
      <section data-step="1">
        <p>Enter vCenter (not an ESXi host). The appliance logs in, read-only, and looks up everything else.</p>
        <label for="vsServer">vCenter address</label>
        <input id="vsServer" type="text" placeholder="vcenter.lab.local or 10.0.0.40" autocomplete="off" spellcheck="false">
        <label for="vsUser">User name</label>
        <input id="vsUser" type="text" placeholder="benchmarkle@vsphere.local" autocomplete="off" spellcheck="false">
        <label for="vsPass">Password</label>
        <input id="vsPass" type="password" autocomplete="new-password">
        <label class="check"><input id="vsInsecure" type="checkbox" checked> Self-signed certificate (the default after installation)</label>
        <p class="hint">An existing account that may create, clone and delete VMs and templates in one folder, use the datastores and port group, and tag VMs: benchmarkle lists the exact privileges (see <em>Privileges for a dedicated account</em> on the card); on a lab, <code>administrator@vsphere.local</code> works. Setup checks them and names every missing one. benchmarkle keeps the password as the secret <code>VSPHERE_PASSWORD</code> of your environment, and this appliance keeps the account root-only for monitoring (the vSphere collector) and the Research Builder's check: use a dedicated account, not your administrator.</p>
      </section>
      <section data-step="2" hidden>
        <p class="hint" id="vsInfo"></p>
        <label for="vsDatacenter">Datacenter</label>
        <select id="vsDatacenter"></select>
        <label for="vsHost">ESXi host</label>
        <select id="vsHost"></select>
        <p class="hint">Builds the templates, and runs every research that doesn't name a host of its own.</p>
        <label for="vsDatastore">Datastore</label>
        <select id="vsDatastore"></select>
        <p class="hint">Holds the templates and, by default, the VM disks (a linked clone stays on the template's datastore).</p>
        <label for="vsNetwork">Port group</label>
        <select id="vsNetwork"></select>
        <p class="hint">The VMs get their address by DHCP on this port group and need internet access (Windows Update, OBUX, Telegraf) and a route to this appliance.</p>
        <label for="vsFolder">VM folder</label>
        <input id="vsFolder" type="text" list="vsFolders" value="benchmarkle" autocomplete="off" spellcheck="false">
        <datalist id="vsFolders"></datalist>
        <p class="hint">Holds the templates; research VMs go in its subfolder <code>research</code>. Setup creates them when they are missing.</p>
      </section>
      <section data-step="3" hidden>
        <p>Packer downloads a URL on this appliance's runner during the first build of a template and uploads it to the datastore; a datastore path (<code>[datastore1] iso/windows_11.iso</code>) is used as it is. Pick at least one Windows version. vSphere needs no driver ISO: VMware Tools come from the ESXi host.</p>
        <div id="vsIsos"></div>
        <p class="hint">Missing one? Add it under <a href="#isoCard" id="vsIsoLink">Installation ISOs</a> first, then come back. Every template gets a failsafe local administrator, which on vSphere is also the account the research VMs are configured with: <code id="vsAdmin">goeucadmin</code> with this appliance's login password.</p>
      </section>
      <section data-step="4" hidden>
        <table class="kv" id="vsReview"></table>
        <p class="hint" id="vsSaveNote"></p>
        <p id="vsProgress" class="hint" hidden></p>
        <ul id="vsChecks" class="checks" hidden></ul>
      </section>
      <div class="hint warn" id="vsError" hidden></div>
    </div>
    <div class="wizard__foot">
      <button id="vsBack" type="button">Back</button>
      <button id="vsNext" class="primary" type="button">Connect</button>
    </div>
  </dialog>
  <dialog id="pveWizard" class="wizard" aria-labelledby="pveTitle">
    <div class="wizard__head">
      <h2 id="pveTitle">Set up Proxmox VE</h2>
      <button id="pveClose" class="small" type="button">Close</button>
    </div>
    <ol class="wizard__steps">
      <li data-step="1">1 Connect</li><li data-step="2">2 Placement</li><li data-step="3">3 ISOs</li><li data-step="4">4 Check &amp; save</li>
    </ol>
    <div class="wizard__body">
      <section data-step="1">
        <p>Enter any node of the cluster. The appliance logs in with the root account to look everything up.</p>
        <label for="pveEndpoint">Proxmox VE address</label>
        <input id="pveEndpoint" type="text" placeholder="pve-01.lab.local or https://10.0.0.6:8006" autocomplete="off" spellcheck="false">
        <label for="pveUser">User</label>
        <input id="pveUser" type="text" value="root@pam" autocomplete="off" spellcheck="false">
        <label for="pvePass">Password</label>
        <input id="pvePass" type="password" autocomplete="new-password">
        <label class="check"><input id="pveInsecure" type="checkbox" checked> Self-signed certificate (the Proxmox VE default)</label>
        <p class="hint">The root password is used once and never stored. benchmarkle's Setup.ps1 creates its own user <code>benchmarkle@pve</code>, the role <code>Benchmarkle</code> and the API token <code>benchmarkle@pve!benchmarkle</code> (its secret goes to GitHub as <code>PROXMOX_API_TOKEN</code>). This appliance also creates a read-only token, <code>goeuc-monitor@pve!appliance</code> (PVEAuditor), for monitoring and the Research Builder's check, and keeps that one.</p>
      </section>
      <section data-step="2" hidden>
        <p class="hint" id="pveInfo"></p>
        <label for="pveNode">Node</label>
        <select id="pveNode"></select>
        <p class="hint" id="pveNodeInfo"></p>
        <label for="pveStorage">Storage for VM disks</label>
        <select id="pveStorage"></select>
        <p class="hint">Holds the templates and, by default, the VM disks. Windows 11 linked clones need block storage (LVM-thin, ZFS, Ceph).</p>
        <label for="pveIsoStorage">Storage for ISOs</label>
        <select id="pveIsoStorage"></select>
        <p class="hint">The node downloads the ISOs into it (several GB each).</p>
        <label for="pveBridge">Bridge</label>
        <select id="pveBridge"></select>
        <label for="pveVlan">VLAN tag (optional)</label>
        <input id="pveVlan" type="number" min="1" max="4094" placeholder="none">
        <p class="hint">The VMs get their address by DHCP on this bridge and need internet access (Windows Update, OBUX, Telegraf) and a route to this appliance.</p>
      </section>
      <section data-step="3" hidden>
        <p>The node downloads each URL once into the ISO storage; a volume id (<code>local:iso/windows_11.iso</code>) is used as it is. Pick at least one Windows version.</p>
        <div id="pveIsos"></div>
        <p class="hint">Missing one? Add it under <a href="#isoCard" id="pveIsoLink">Installation ISOs</a> first, then come back. The node must reach this appliance on port 8090. Every template gets a failsafe local administrator, which on Proxmox VE is also the research VMs' account: <code id="pveAdmin">goeucadmin</code> with this appliance's login password.</p>
      </section>
      <section data-step="4" hidden>
        <table class="kv" id="pveReview"></table>
        <p class="hint" id="pveSaveNote"></p>
        <p id="pveProgress" class="hint" hidden></p>
        <ul id="pveChecks" class="checks" hidden></ul>
      </section>
      <div class="hint warn" id="pveError" hidden></div>
    </div>
    <div class="wizard__foot">
      <button id="pveBack" type="button">Back</button>
      <button id="pveNext" class="primary" type="button">Connect</button>
    </div>
  </dialog>
  <dialog id="ntxWizard" class="wizard" aria-labelledby="ntxTitle">
    <div class="wizard__head">
      <h2 id="ntxTitle">Set up Nutanix CE</h2>
      <button id="ntxClose" class="small" type="button">Close</button>
    </div>
    <ol class="wizard__steps">
      <li data-step="1">1 Connect</li><li data-step="2">2 Cluster</li><li data-step="3">3 ISOs</li><li data-step="4">4 Check &amp; save</li>
    </ol>
    <div class="wizard__body">
      <section data-step="1">
        <p>Enter Prism Central (not Prism Element). The appliance logs in, read-only, and looks up everything else.</p>
        <label for="ntxEndpoint">Prism Central address</label>
        <input id="ntxEndpoint" type="text" placeholder="pc.lab.local, 10.0.0.30 or https://pc.lab.local:9440" autocomplete="off" spellcheck="false">
        <label for="ntxUser">User name</label>
        <input id="ntxUser" type="text" placeholder="admin" autocomplete="off" spellcheck="false">
        <label for="ntxPass">Password</label>
        <input id="ntxPass" type="password" autocomplete="new-password">
        <label class="check"><input id="ntxInsecure" type="checkbox" checked> Self-signed certificate (the Community Edition default)</label>
        <p class="hint">The user needs to list clusters, subnets, storage containers and images, create and delete VMs and images: on a lab, a local Prism Central user with the Prism Admin role. benchmarkle keeps the password as the secret <code>NUTANIX_PASSWORD</code> of your environment, and this appliance keeps the account root-only for monitoring (the Prism Element collector, on the cluster's address) and the Research Builder's check: use a dedicated account, not your administrator.</p>
      </section>
      <section data-step="2" hidden>
        <p class="hint" id="ntxPcInfo"></p>
        <label for="ntxCluster">Cluster</label>
        <select id="ntxCluster"></select>
        <p class="hint" id="ntxClusterInfo"></p>
        <label for="ntxSubnet">Subnet</label>
        <select id="ntxSubnet"></select>
        <p class="hint" id="ntxSubnetInfo">The VMs get their address by DHCP on this subnet and need internet access (Windows Update, OBUX, Telegraf) and a route to this appliance.</p>
        <label for="ntxContainer">Storage container</label>
        <select id="ntxContainer"></select>
        <p class="hint">Holds the image and the VM disks (thin). <em>Cluster default</em> uses the cluster's default container.</p>
      </section>
      <section data-step="3" hidden>
        <p>Prism Central downloads an ISO from this appliance once and keeps it as an image. Pick where each one comes from; at least one Windows version, and the VirtIO drivers.</p>
        <div id="ntxIsos"></div>
        <p class="hint">Missing one? Add it under <a href="#isoCard" id="ntxIsoLink">Installation ISOs</a> first, then come back. Every image gets a failsafe local administrator: <code id="ntxAdmin">goeucadmin</code> with this appliance's login password.</p>
      </section>
      <section data-step="4" hidden>
        <table class="kv" id="ntxReview"></table>
        <p class="hint" id="ntxSaveNote"></p>
        <p id="ntxProgress" class="hint" hidden></p>
        <ul id="ntxChecks" class="checks" hidden></ul>
      </section>
      <div class="hint warn" id="ntxError" hidden></div>
    </div>
    <div class="wizard__foot">
      <button id="ntxBack" type="button">Back</button>
      <button id="ntxNext" class="primary" type="button">Connect</button>
    </div>
  </dialog>
  <script>
    // Signed in through the /login page: a session that ends (signed out elsewhere, expired, password changed)
    // makes the appliance's API answer 401; go back to the sign-in page instead of showing errors.
    (() => {
      const nativeFetch = window.fetch.bind(window);
      let leaving = false;
      window.fetch = async (...args) => {
        const res = await nativeFetch(...args);
        const url = String(args[0] && args[0].url ? args[0].url : args[0]);
        if (res.status === 401 && !leaving && (url.startsWith('/api/') || url.startsWith(location.origin + '/api/'))) {
          leaving = true;
          location.href = '/login?next=' + encodeURIComponent(location.pathname + location.hash);
        }
        return res;
      };
      const signOut = document.getElementById('signOut');
      nativeFetch('/api/session/status', { cache: 'no-store' }).then((r) => r.ok ? r.json() : {}).then((s) => {
        if (s.login_page) signOut.hidden = false;
      }).catch(() => {});
      signOut.addEventListener('click', async (e) => {
        e.preventDefault();
        leaving = true;
        try { await nativeFetch('/api/session/logout', { method: 'POST' }); } catch (err) { /* signed out below anyway */ }
        location.href = '/login';
      });
    })();
    // Activity panel: one entry per action, newest first, with a timer, progress and output.
    const activity = document.getElementById('activity');
    const activityLog = document.getElementById('activityLog');
    const wideLayout = window.matchMedia('(min-width: 1180px)');
    const MAX_OUTPUT = 200000;
    function fmtElapsed(ms) {
      const s = Math.max(0, Math.floor(ms / 1000));
      return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s`;
    }
    const act = {
      entries: [],
      add(title, quiet) {
        const el = document.createElement('div');
        el.className = 'act running';
        el.innerHTML = '<div class="act__head"><span class="act__icon"></span><span class="act__title"></span><span class="act__time"></span></div>' +
          '<div class="act__status"></div><div class="act__bar"><span></span></div><pre hidden></pre>';
        el.querySelector('.act__title').textContent = title;
        el.querySelector('.act__head').addEventListener('click', () => el.classList.toggle('collapsed'));
        const out = el.querySelector('pre');
        const e = {
          el, out, running: true, start: Date.now(), clock: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
          statusEl: el.querySelector('.act__status'), timeEl: el.querySelector('.act__time'), bar: el.querySelector('.act__bar'),
          status(...parts) { this.statusEl.replaceChildren(...parts.filter((p) => p !== undefined && p !== null)); return this; },
          output(text) {
            text = text || '';
            if (text.length > MAX_OUTPUT) text = '...\n' + text.slice(-MAX_OUTPUT);
            const pinned = out.scrollHeight - out.scrollTop - out.clientHeight < 24;
            out.hidden = !text;
            if (out.textContent !== text) out.textContent = text;
            if (pinned) out.scrollTop = out.scrollHeight;
            return this;
          },
          progress(fraction) {
            this.bar.classList.add('det');
            this.bar.firstChild.style.width = `${Math.round(Math.min(1, Math.max(0.03, fraction)) * 100)}%`;
          },
          finish(ok, ...statusParts) {
            if (!this.running) return;
            this.running = false;
            el.classList.remove('running');
            el.classList.add(ok ? 'ok' : 'err');
            el.querySelector('.act__icon').textContent = ok ? '✓' : '✕';
            if (statusParts.length) this.status(...statusParts);
            act.tick();
            this.timeEl.textContent = `${this.clock} · ${fmtElapsed(Date.now() - this.start)}`;
            act.count();
          }
        };
        activityLog.prepend(el);
        this.entries.unshift(e);
        while (this.entries.length > 30) {
          const i = this.entries.map((x) => x.running).lastIndexOf(false);
          if (i < 0) break;
          this.entries.splice(i, 1)[0].el.remove();
        }
        document.getElementById('activityEmpty').hidden = true;
        if (!quiet && !wideLayout.matches) activity.scrollIntoView({ behavior: 'smooth', block: 'start' });
        this.tick(); this.count();
        return e;
      },
      tick() { this.entries.filter((e) => e.running).forEach((e) => { e.timeEl.textContent = `${e.clock} · ${fmtElapsed(Date.now() - e.start)}`; }); },
      count() {
        const n = this.entries.filter((e) => e.running).length;
        const badge = document.getElementById('activityBadge');
        setBadge(badge, n ? `${n} running` : 'idle', n ? 'ok' : '');
        // Folded: a new action doesn't open the panel, the badge pulses instead.
        if (n > (this.lastCount || 0) && document.body.classList.contains('act-folded')) {
          badge.classList.remove('pulse'); void badge.offsetWidth; badge.classList.add('pulse');
        }
        this.lastCount = n;
        // Tab counts, and a note when the chosen tab has nothing to show
        const all = this.entries.length;
        const counts = { all, running: n, complete: all - n };
        Object.entries(counts).forEach(([k, v]) => { const el = document.querySelector(`.act-tabs [data-n=${k}]`); if (el) el.textContent = v ? String(v) : ''; });
        const tab = activityLog.dataset.tab || 'all';
        const tabEmpty = document.getElementById('activityTabEmpty');
        tabEmpty.textContent = tab === 'running' ? 'Nothing is running right now.' : 'Nothing has finished yet.';
        tabEmpty.hidden = !all || counts[tab] > 0;
      }
    };
    setInterval(() => act.tick(), 1000);

    // Activity folds to a strip (wide screens) or to its header (narrow); remembered per browser.
    const activityToggle = document.getElementById('activityToggle');
    function setActivityFolded(folded, save) {
      document.body.classList.toggle('act-folded', folded);
      activityToggle.setAttribute('aria-expanded', String(!folded));
      activityToggle.title = folded ? 'Show the Activity panel' : 'Fold the Activity panel';
      if (save) { try { if (folded) localStorage.setItem('goeuc.fold.activity', '1'); else localStorage.removeItem('goeuc.fold.activity'); } catch (err) { /* private mode */ } }
    }
    activityToggle.addEventListener('click', (e) => { e.stopPropagation(); setActivityFolded(!document.body.classList.contains('act-folded'), true); });
    activity.addEventListener('click', (e) => {
      if (document.body.classList.contains('act-folded') && !e.target.closest('#activityToggle')) setActivityFolded(false, true);
    });
    activity.expand = () => setActivityFolded(false, true);
    try { setActivityFolded(localStorage.getItem('goeuc.fold.activity') === '1', false); } catch (err) { setActivityFolded(false, false); }
    // Clear is remembered per browser: after a reload, finished jobs from before it don't come back.
    function activityClearedAt() { try { return Number(localStorage.getItem('goeuc.activity.cleared')) || 0; } catch (err) { return 0; } }
    document.getElementById('activityClear').addEventListener('click', () => {
      try { localStorage.setItem('goeuc.activity.cleared', String(Date.now())); } catch (err) { /* private mode */ }
      act.entries = act.entries.filter((e) => { if (!e.running) e.el.remove(); return e.running; });
      document.getElementById('activityEmpty').hidden = act.entries.length > 0;
      act.count();
    });
    // Activity tabs (remembered per browser); they stay usable while an action runs.
    const actTabs = document.querySelectorAll('.act-tabs [data-tab]');
    function showActTab(tab, save) {
      if (!['all', 'running', 'complete'].includes(tab)) tab = 'all';
      activityLog.dataset.tab = tab;
      actTabs.forEach((b) => b.setAttribute('aria-selected', String(b.dataset.tab === tab)));
      if (save) { try { localStorage.setItem('goeuc.activity.tab', tab); } catch (err) { /* private mode */ } }
      act.count();
    }
    actTabs.forEach((b) => b.addEventListener('click', () => showActTab(b.dataset.tab, true)));
    try { showActTab(localStorage.getItem('goeuc.activity.tab') || 'all', false); } catch (err) { showActTab('all', false); }
    function lastLine(text) {
      const lines = (text || '').split('\n').map((l) => l.trim()).filter(Boolean);
      return lines.length ? lines[lines.length - 1].slice(0, 200) : '';
    }
    function link(href, text) {
      const a = document.createElement('a'); a.href = href; a.target = '_blank'; a.rel = 'noopener'; a.textContent = text; return a;
    }

    function setBusyState(disabled) {
      document.querySelectorAll('button').forEach((button) => { if (button.id !== 'activityClear' && !button.closest('.act-tabs, #ntxWizard, #vsWizard, #pveWizard')) button.disabled = disabled; });
    }

    // Run an API call as an Activity entry and return { res, payload, entry }. keepOpen: on success the
    // entry stays running for the caller to follow (a background job or a research run).
    async function runAction(startMessage, url, options, describe, keepOpen) {
      const entry = act.add(startMessage.replace(/\.\.\.$/, ''));
      entry.status('Working...');
      setBusyState(true);
      try {
        const res = await fetch(url, Object.assign({ method: 'POST' }, options || {}));
        const isJson = (res.headers.get('Content-Type') || '').includes('application/json');
        const payload = isJson ? await res.json() : { output: await res.text() };
        const ok = res.ok && payload.ok !== false;
        entry.output(payload.output || '');
        const text = describe(res, payload);
        if (keepOpen && ok) entry.status(text); else entry.finish(ok, text);
        return { res, payload, entry };
      } catch (err) {
        entry.output(String(err)).finish(false, 'Request failed.');
        return null;
      } finally {
        setBusyState(false);
      }
    }

    // A long maintenance command whose output arrives while it runs (?stream=1, ends with its exit code).
    async function runStream(title, url, doneText, failText) {
      const entry = act.add(title);
      entry.status('Starting...');
      setBusyState(true);
      let text = '';
      const marker = /\n?\[go-euc\] exit code (\d+)\s*$/;
      try {
        const res = await fetch(url + '?stream=1', { method: 'POST' });
        if (!res.ok || !res.body) throw new Error(`The appliance answered ${res.status}.`);
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          text += decoder.decode(value, { stream: true });
          const shown = text.replace(marker, '');
          entry.output(shown).status(lastLine(shown) || 'Running...');
        }
        text += decoder.decode();
        const m = text.match(marker);
        entry.output(text.replace(marker, ''));
        if (!m) entry.finish(false, 'The connection closed before the end (a service may have restarted). The command carries on: check again in a minute.');
        else entry.finish(m[1] === '0', m[1] === '0' ? doneText : `${failText} (exit code ${m[1]}).`);
      } catch (err) {
        entry.finish(false, `${failText}: ${err.message || err}`);
      } finally {
        setBusyState(false);
      }
    }

    document.getElementById('refreshBtn').addEventListener('click', () => runStream(
      'Fetching the latest Telegraf Windows package', '/api/refresh-telegraf',
      'Telegraf package refreshed.', 'Telegraf package refresh returned an error'));

    document.getElementById('fullUpdateBtn').addEventListener('click', () => runStream(
      'Full appliance update', '/api/full-update', 'Full update completed.', 'Full update returned an error'));

    document.getElementById('renewLeBtn').addEventListener('click', () => runAction(
      "Renewing Let's Encrypt certificate...", '/api/renew-letsencrypt', null,
      (res, payload) => payload.message || (res.ok ? 'Certificate renewal completed.' : 'Certificate renewal returned an error.')));

    document.getElementById('letsencryptForm').addEventListener('submit', (event) => {
      event.preventDefault();
      const form = event.target;
      const domain = form.elements.domain.value.trim().toLowerCase();
      const email = form.elements.email.value.trim();
      runAction("Saving Let's Encrypt settings and requesting certificate...", '/api/configure-letsencrypt', {
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ domain, email })
      }, (res, payload) => res.ok ? `Certificate applied for ${payload.domain}.` : (payload.message || 'Certificate request returned an error.'))
        .then(() => loadHostname());
    });

    // Monitoring (Telegraf collectors) inside the On-Prem hypervisor cards, all using /api/collectors/<type>/...
    function setBadge(badge, text, kind) {
      badge.textContent = text;
      badge.className = 'badge' + (kind ? ' ' + kind : '');
    }

    async function loadCollector(card) {
      const type = card.dataset.collector;
      const form = card.querySelector('form');
      const statusLine = card.querySelector('[data-role=status]');
      const badge = card.querySelector('[data-role=badge]');
      try {
        const res = await fetch(`/api/collectors/${type}/status`, { cache: 'no-store' });
        const s = await res.json();
        if (!s.configured) {
          setBadge(badge, 'not configured', '');
          statusLine.textContent = 'Not configured yet.';
          form.elements.password.placeholder = '';
          return;
        }
        if (s.container_status === 'running') {
          setBadge(badge, 'running', 'ok');
        } else if (s.enabled) {
          setBadge(badge, s.container_status, 'err');
        } else {
          setBadge(badge, 'stopped', '');
        }
        statusLine.textContent = `${s.address} as ${s.username} - container ${s.container} (${s.container_status})`;
        form.elements.address.value = s.address;
        form.elements.username.value = s.username;
        form.elements.verify_tls.checked = Boolean(s.verify_tls);
        form.elements.password.placeholder = s.password_set ? 'Saved - leave blank to keep' : '';
      } catch (err) {
        setBadge(badge, 'unknown', 'err');
        statusLine.textContent = 'Unable to load collector status.';
      }
    }

    // Proxmox VE Metric Server (push) settings for this appliance.
    async function loadProxmoxPush() {
      const table = document.getElementById('proxmoxPushTable');
      const cmd = document.getElementById('proxmoxPushCmd');
      try {
        const res = await fetch('/api/proxmox-metric-server', { cache: 'no-store' });
        const s = await res.json();
        const rows = [
          ['Server', s.server], ['Port', String(s.port)], ['Protocol', 'HTTPS'],
          ['Organization', s.organization], ['Bucket', s.bucket], ['Token', s.token || '(not available)'],
          ['API Path Prefix (Advanced)', s.api_path_prefix],
          ['Verify Certificate (Advanced)', s.verify_certificate ? 'Yes' : 'No (self-signed certificate)']
        ];
        table.textContent = '';
        rows.forEach(([key, value]) => {
          const tr = table.insertRow();
          tr.insertCell().textContent = key;
          tr.insertCell().textContent = value;
        });
        cmd.textContent = `pvesh create /cluster/metrics/server/goeuc --type influxdb --server ${s.server} --port ${s.port} ` +
          `--influxdbproto https --api-path-prefix ${s.api_path_prefix} --organization ${s.organization} ` +
          `--bucket ${s.bucket} --token ${s.token} --verify-certificate ${s.verify_certificate ? 1 : 0}`;
      } catch (err) {
        cmd.textContent = 'Unable to load Metric Server settings.';
      }
    }
    loadProxmoxPush();

    // Public host name override (APPLIANCE_PUBLIC_HOSTNAME).
    async function loadHostname() {
      const badge = document.getElementById('hostnameBadge');
      try {
        const res = await fetch('/api/public-hostname', { cache: 'no-store' });
        const h = await res.json();
        document.getElementById('publicHostname').value = h.hostname || '';
        document.getElementById('hostnameBase').textContent = (h.base_url || '?') + '/';
        const labels = { override: 'host name set', letsencrypt: "Let's Encrypt domain", ip: 'IP address' };
        setBadge(badge, labels[h.source] || 'unknown', h.source === 'ip' ? '' : 'ok');
        const domain = document.getElementById('leDomain');
        if (h.letsencrypt_domain && !domain.value) domain.value = h.letsencrypt_domain;
        setBadge(document.getElementById('certBadge'),
          h.letsencrypt_domain ? `Let's Encrypt: ${h.letsencrypt_domain}` : h.tls_verify ? 'trusted' : 'self-signed',
          h.letsencrypt_domain || h.tls_verify ? 'ok' : '');
      } catch (err) {
        setBadge(badge, 'unknown', 'err');
        setBadge(document.getElementById('certBadge'), 'unknown', 'err');
      }
    }
    loadHostname();

    async function saveHostname(value) {
      await runAction(value ? `Setting the public host name to ${value}...` : 'Clearing the public host name...',
        '/api/public-hostname', {
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ hostname: value })
        }, (res, payload) => payload.message || (res.ok ? 'Public host name saved.' : 'Setting the public host name returned an error.'));
      loadHostname();
      loadProxmoxPush();
    }
    document.getElementById('hostnameForm').addEventListener('submit', (event) => {
      event.preventDefault();
      saveHostname(event.target.elements.hostname.value.trim());
    });
    document.getElementById('hostnameClearBtn').addEventListener('click', () => saveHostname(''));

    // Setup steps 4-6 and Testing (GO-EUC/benchmarkle).
    const bm = {
      status: null, research: [], pollTimer: null, jobs: {}, runs: {}, firstLoad: true,
      async get(path) { const r = await fetch('/api/benchmarkle/' + path, { cache: 'no-store' }); return r.json(); },
      async call(path, body) {
        const r = await fetch('/api/benchmarkle/' + path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
        return r.json();
      },
      post(path, body, start, done, keepOpen) {
        return runAction(start, '/api/benchmarkle/' + path, {
          headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {})
        }, (res, payload) => payload.message || (res.ok ? done : 'The step returned an error.'), keepOpen);
      }
    };
    const CLOUD_LABEL = { azure: 'Azure', aws: 'AWS', gcp: 'GCP', nutanix: 'Nutanix', vsphere: 'vSphere', proxmox: 'Proxmox VE' };
    const CLOUD_NAME = { azure: 'Azure', aws: 'AWS', gcp: 'Google Cloud', nutanix: 'Nutanix CE', vsphere: 'VMware vSphere', proxmox: 'Proxmox VE' };
    const ONPREM = ['nutanix', 'vsphere', 'proxmox'];

    // A background job (a sign-in, a Setup.ps1) followed in an Activity entry through the status polls.
    // prompt: what to show while it waits for the person (nodes for e.status), showLog: stream the job's output.
    function followJob(key, title, job, prompt, showFinished, showLog) {
      let e = bm.jobs[key];
      const finished = job.state === 'succeeded' || job.state === 'failed';
      if ((!e || !e.running) && job.state === 'running') e = bm.jobs[key] = act.add(title, true);
      const cleared = activityClearedAt();
      const clearedAway = cleared && (!job.finished || Date.parse(job.finished) <= cleared);
      if (!e && finished && showFinished && !clearedAway) e = bm.jobs[key] = act.add(title, true);
      if (!e || !e.running) return;
      if (showLog) e.output(job.log);
      if (prompt && job.state === 'running') {
        e.status(...prompt);
      } else if (job.state === 'running') {
        e.status(showLog ? (lastLine(job.log) || 'Running...') : 'Waiting for the sign-in...');
      }
      if (finished) {
        const ok = job.state === 'succeeded';
        e.finish(ok, ok ? `${title}: done.` : job.exit_code === null ? `${title}: stopped.`
          : `${title} failed (exit code ${job.exit_code}). ${showLog ? '' : lastLine(job.log)}`);
      }
    }

    // A research run on GitHub, job by job, until it completes.
    function followRun(run, entry) {
      if (bm.runs[run.id]) return;
      const e = bm.runs[run.id] = entry || act.add(run.title || `Run ${run.id}`, true);
      const list = document.createElement('ul'); list.className = 'jobs';
      e.out.before(list);
      const icon = (j) => j.status !== 'completed' ? (j.status === 'in_progress' ? '●' : '○')
        : ({ success: '✓', skipped: '–', cancelled: '✕', failure: '✕' }[j.conclusion] || '•');
      const poll = async () => {
        let r = null;
        try { r = await bm.call('run-progress', { id: run.id }); } catch (err) { r = null; }
        if (r && r.ok) {
          const jobs = r.jobs || [];
          const done = jobs.filter((j) => j.status === 'completed').length;
          list.replaceChildren(...jobs.map((j) => {
            const li = document.createElement('li');
            const name = document.createElement('span'); name.textContent = `${icon(j)} ${j.name}`;
            const state = document.createElement('span');
            state.textContent = j.status === 'completed' ? j.conclusion
              : j.status === 'in_progress' ? `step ${Math.min(j.steps_done + 1, j.steps || 1)}/${j.steps || '?'}${j.step ? ': ' + j.step : ''}` : j.status;
            li.append(name, state); return li;
          }));
          const summary = jobs.length ? `${done} of ${jobs.length} jobs done · ` : `${r.run.status} · `;
          if (r.run.status === 'completed') {
            e.finish(r.run.conclusion === 'success', `Run ${r.run.conclusion} · `, link(r.run.url, 'open on GitHub'));
            loadRuns(true);
            return;
          }
          e.status(summary, link(r.run.url, 'open on GitHub'));
          if (jobs.length) e.progress(done / jobs.length);
        }
        setTimeout(poll, 10000);
      };
      poll();
    }
    function bmText(id, text) { document.getElementById(id).textContent = text; }
    function needsHint(id, text) { const el = document.getElementById(id); el.textContent = text; el.hidden = !text; }

    // What a cloud card still needs from the steps before it ('' when nothing).
    function cloudNeeds(s) {
      if (!s.github.configured) return 'Do Setup step 5 GitHub access first (token, then Set up environment).';
      if (!s.environment.slug) return 'Do Setup step 5 first: Set up environment (Setup.ps1 writes into that environment).';
      return '';
    }

    // benchmarkle's Research workflow on the configured ref (go-euc-benchmarkle.py, workflow_features): whether every
    // job, validate only too, runs on this appliance's runner, and whether it takes a research JSON.
    function everyJobOnRunner() { return !!(bm.status && (bm.status.workflow || {}).self_hosted); }
    function noJsonText() { return `benchmarkle ${bm.status.ref} can't run a JSON of your own yet: open a pull request with it instead (Design a research).`; }
    function runnerProblem() {
      const r = (bm.status && bm.status.runner) || {};
      const also = everyJobOnRunner() ? 'Validate only needs it too.' : 'Validate only works now.';
      if (!r.registered || !r.matches_environment) return `Runs need this appliance's self-hosted runner: start it under Setup step 5. ${also}`;
      if (!(r.github && r.github.status === 'online')) return `The self-hosted runner is offline, so a run would wait in GitHub's queue: start it again under Setup step 5. ${also}`;
      return '';
    }

    // Readiness of the environment for a real run of a research in this cloud: [text, ready].
    function readiness(cloud) {
      const s = bm.status;
      if (!s || !s.environment.slug) return ['', false];
      if (everyJobOnRunner() && runnerProblem()) return [runnerProblem(), false];  // first: nothing starts without it
      const envMissing = s.environment.missing || [];
      if (envMissing.length) return [`Real runs need Setup step 5 (Set up environment) again: your environment lacks ${envMissing.join(', ')}. Validate only works now.`, false];
      const c = Object.keys(CLOUD_LABEL).includes(cloud) ? s[cloud] : null;  // a pasted JSON can say anything
      if (!c) return [`This research's cloud (${cloud}) isn't supported here. Validate only works.`, false];
      if (c.available === false) return [`${c.unavailable_reason || 'This cloud is not in benchmarkle yet'}. Validate only works.`, false];
      const onprem = ONPREM.includes(cloud);
      if (!c.ready) return [`Real runs of ${CLOUD_LABEL[cloud]} research need ${onprem ? 'On-Prem' : 'Cloud'} Providers > ${CLOUD_NAME[cloud]} first: your environment has no ${c.missing.join(', ')} yet. Validate only works now.`, false];
      if (onprem || everyJobOnRunner()) {
        if (runnerProblem()) return [runnerProblem(), false];
        const r = s.runner;
        return [`Your environment has everything a real ${CLOUD_LABEL[cloud]} run needs; it runs on ${r.name}${r.github.busy ? ' (busy now: it queues behind the current job)' : ''}.${onprem ? ' A research\'s first run of an image builds it first (1 to 3 hours).' : ''}`, true];
      }
      return [`Your environment has everything a real ${CLOUD_LABEL[cloud]} run needs.`, true];
    }
    function showReadiness() {
      document.getElementById('runnerCloudNote').textContent = everyJobOnRunner() ? 'Your benchmarkle version runs every job on it, cloud research and validations too.' : 'Cloud research doesn\'t need it.';
      const f = bm.research.find((x) => x.config === document.getElementById('bmResearch').value);
      const json = bmSource() === 'json';
      const [text, ok] = json && bm.status && (bm.status.workflow || {}).config_json === false ? [noJsonText(), false]
        : readiness(json ? readBmJson().cloud || 'azure' : f ? f.cloud || 'azure' : 'azure');
      bmText('bmReadyInfo', text);
      document.getElementById('bmReadyInfo').style.color = ok ? 'var(--accent)' : '#f0b429';
    }

    function renderAzure(s) {
      const az = s.azure;
      const login = az.login.state, setup = az.setup.state;
      let badge = 'not signed in', kind = '';
      if (az.account) badge = 'signed in: Run Setup.ps1 next';
      if (az.ready) { badge = 'set up'; kind = 'ok'; }
      if (login === 'running') { badge = 'signing in...'; kind = ''; }
      if (setup === 'running') { badge = 'Setup.ps1 running...'; kind = ''; }
      if (setup === 'failed' && az.setup.exit_code !== null) { badge = 'Setup.ps1 failed'; kind = 'err'; }
      setBadge(document.getElementById('azureBadge'), badge, kind);
      needsHint('azureNeeds', az.ready ? '' : cloudNeeds(s));
      const device = document.getElementById('azDevice');
      if (az.device) {
        device.hidden = false;
        device.innerHTML = '';
        device.append('Open ');
        const a = document.createElement('a'); a.href = az.device.url; a.target = '_blank'; a.rel = 'noopener'; a.textContent = az.device.url;
        device.append(a, ' and enter the code ');
        const code = document.createElement('code'); code.textContent = az.device.code; code.style.fontSize = '1.4em';
        device.append(code, '. This page continues when you have signed in.');
      } else {
        device.hidden = login !== 'failed' || az.login.exit_code === null;
        if (!device.hidden) device.textContent = 'Sign-in failed or expired: ' + (az.login.log || '').split('\n').slice(-2).join(' ');
      }
      document.getElementById('azureSetup').hidden = !az.account || login === 'running';
      document.getElementById('azSignOutBtn').hidden = !az.account || login === 'running' || setup === 'running';
      if (az.account && !document.getElementById('azSubscription').options.length) loadSubscriptions(az.account.subscription_id);
      let prompt = null;
      if (az.device) { const code = document.createElement('code'); code.textContent = az.device.code; prompt = ['Open ', link(az.device.url, az.device.url), ' and enter ', code]; }
      followJob('azLogin', 'Azure sign-in', az.login, prompt, false, false);
      followJob('azSetup', 'Azure Setup.ps1', az.setup, null, bm.firstLoad, true);
      return login === 'running' || setup === 'running';
    }

    function renderAws(s) {
      const aws = s.aws;
      const login = aws.login.state, setup = aws.setup.state;
      let badge = 'not signed in', kind = '';
      if (aws.account) badge = 'signed in: Run Setup.ps1 next';
      if (aws.ready) { badge = 'set up'; kind = 'ok'; }
      if (login === 'running') { badge = 'signing in...'; kind = ''; }
      if (setup === 'running') { badge = 'Setup.ps1 running...'; kind = ''; }
      if (setup === 'failed' && aws.setup.exit_code !== null) { badge = 'Setup.ps1 failed'; kind = 'err'; }
      if (!(s.tools || {}).aws) { badge = 'AWS CLI missing'; kind = 'err'; }
      setBadge(document.getElementById('awsBadge'), badge, kind);
      needsHint('awsNeeds', !(s.tools || {}).aws ? 'The AWS CLI is not installed yet: run Maintenance > Run Full Appliance Update.'
        : aws.ready ? '' : cloudNeeds(s));
      const region = document.getElementById('awsRegion');
      if (!bm.awsRegionSet) { region.value = aws.region || 'eu-central-1'; bm.awsRegionSet = true; }
      const box = document.getElementById('awsCodeBox');
      const linkBox = document.getElementById('awsSignInLink');
      box.hidden = !aws.sign_in;
      if (aws.sign_in && linkBox.dataset.url !== aws.sign_in.url) {
        linkBox.dataset.url = aws.sign_in.url;
        linkBox.textContent = '';
        linkBox.append('Open ', link(aws.sign_in.url, 'the AWS sign-in page'),
          ' (on any device), sign in, then paste the authorization code it shows below. The link and the code only work for this sign-in.');
      }
      if (!aws.sign_in) { delete linkBox.dataset.url; document.getElementById('awsCode').value = ''; }
      document.getElementById('awsSetup').hidden = !aws.account || login === 'running';
      document.getElementById('awsSignOutBtn').hidden = !aws.account || login === 'running' || setup === 'running';
      if (!bm.awsSetupSet && aws.account) {
        document.getElementById('awsSetupRegion').value = aws.setup_region || aws.region || 'eu-central-1';
        document.getElementById('awsResearchRegions').value = aws.research_regions || '';
        bm.awsSetupSet = true;
      }
      if (aws.account && !bm.awsRegionsLoaded) { bm.awsRegionsLoaded = true; loadAwsRegions(); }
      const prompt = aws.sign_in ? ['Open ', link(aws.sign_in.url, 'the AWS sign-in page'), ', sign in, and paste the code under Cloud Providers > AWS.'] : null;
      followJob('awsLogin', 'AWS sign-in', aws.login, prompt, false, false);
      followJob('awsSetup', 'AWS Setup.ps1', aws.setup, null, bm.firstLoad, true);
      return login === 'running' || setup === 'running';
    }

    function renderGcp(s) {
      const g = s.gcp;
      const login = g.login.state, setup = g.setup.state;
      const available = g.available !== false;
      let badge = 'not signed in', kind = '';
      if (g.account) badge = 'signed in: Run Setup.ps1 next';
      if (g.ready) { badge = 'set up'; kind = 'ok'; }
      if (login === 'running') { badge = 'signing in...'; kind = ''; }
      if (setup === 'running') { badge = 'Setup.ps1 running...'; kind = ''; }
      if (setup === 'failed' && g.setup.exit_code !== null) { badge = 'Setup.ps1 failed'; kind = 'err'; }
      if (!(s.tools || {}).gcloud) { badge = 'gcloud missing'; kind = 'err'; }
      if (!available) { badge = 'not in benchmarkle yet'; kind = ''; }
      setBadge(document.getElementById('gcpBadge'), badge, kind);
      document.getElementById('gcpControls').disabled = !available;
      document.getElementById('bmGcpDoc').hidden = !available;
      document.getElementById('gcpDocLinks').hidden = !available;
      document.getElementById('bmAwsSep').textContent = available ? ',' : ' and';
      needsHint('gcpNeeds', !available ? `${g.unavailable_reason}. This card works once benchmarkle has Google Cloud support; nothing to update on the appliance.`
        : !(s.tools || {}).gcloud ? 'The Google Cloud CLI is not installed yet: run Maintenance > Run Full Appliance Update.'
        : g.ready ? '' : cloudNeeds(s));
      const box = document.getElementById('gcpCodeBox');
      const linkBox = document.getElementById('gcpSignInLink');
      box.hidden = !g.sign_in;
      if (g.sign_in && linkBox.dataset.url !== g.sign_in.url) {
        linkBox.dataset.url = g.sign_in.url;
        linkBox.textContent = '';
        linkBox.append('Open ', link(g.sign_in.url, 'the Google sign-in page'),
          ' (on any device), sign in, then paste the verification code it shows below. The link and the code only work for this sign-in.');
      }
      if (!g.sign_in) { delete linkBox.dataset.url; document.getElementById('gcpCode').value = ''; }
      document.getElementById('gcpSetup').hidden = !g.account || login === 'running';
      document.getElementById('gcpSignOutBtn').hidden = !g.account || login === 'running' || setup === 'running';
      if (!bm.gcpSetupSet && g.account) {
        document.getElementById('gcpRegion').value = g.region || 'europe-west4';
        document.getElementById('gcpProject').value = g.project || '';
        bm.gcpBillingSaved = g.billing_account || '';
        bm.gcpSetupSet = true;
      }
      if (!g.account) bm.gcpBillingFor = null;
      else if (login !== 'running' && bm.gcpBillingFor !== g.account.account) { bm.gcpBillingFor = g.account.account; loadGcpBilling(); }
      // Setup.ps1 stopped on billing (none, several, or no right to link one): open the help
      if (setup === 'failed' && /billing/i.test(g.setup.log || '') && bm.gcpBillingHelpShown !== g.setup.log) {
        bm.gcpBillingHelpShown = g.setup.log;
        document.getElementById('gcpBillingHelp').open = true;
        loadGcpBilling();
      }
      if (available && !bm.gcpRegionsLoaded) { bm.gcpRegionsLoaded = true; loadGcpRegions(); }
      const prompt = g.sign_in ? ['Open ', link(g.sign_in.url, 'the Google sign-in page'), ', sign in, and paste the code under Cloud Providers > Google Cloud.'] : null;
      followJob('gcpLogin', 'Google Cloud sign-in', g.login, prompt, false, false);
      followJob('gcpSetup', 'Google Cloud Setup.ps1', g.setup, null, bm.firstLoad, true);
      return login === 'running' || setup === 'running';
    }

    async function loadGcpBilling() {
      const select = document.getElementById('gcpBilling');
      const note = document.getElementById('gcpBillingNote');
      note.textContent = 'Looking up your billing accounts...';
      let r;
      try { r = await bm.get('gcp-billing'); } catch (err) { note.textContent = 'Could not look up your billing accounts.'; return; }
      if (r.account) document.getElementById('gcpBillingUser').textContent = r.account;
      const keep = select.value || bm.gcpBillingSaved || '';
      select.length = 1;
      (r.accounts || []).forEach((a) => {
        const o = document.createElement('option'); o.value = a.id; o.textContent = a.name ? `${a.name} (${a.id})` : a.id; select.append(o);
      });
      if (keep && ![...select.options].some((o) => o.value === keep)) {
        const o = document.createElement('option'); o.value = keep; o.textContent = `${keep} (saved; not in your open accounts)`; select.append(o);
      }
      select.value = keep;
      const n = (r.accounts || []).length;
      if (r.ok === false) note.textContent = r.message || 'Could not list your billing accounts.';
      else if (!r.signed_in) note.textContent = 'Automatic: an existing project keeps its billing; a new one gets your only open billing account.';
      else if (n === 0) { note.textContent = `No open billing account found for ${r.account}. Only needed when the project has no billing yet: see "Need a billing account?" below.`; document.getElementById('gcpBillingHelp').open = true; }
      else if (n === 1) note.textContent = 'One open billing account: Automatic links it to a new project (an existing project keeps its billing).';
      else note.textContent = `${n} open billing accounts: for a new project, choose the one to link.`;
    }

    document.getElementById('gcpBillingRefresh').addEventListener('click', () => loadGcpBilling());

    async function loadGcpRegions() {
      let r;
      try { r = await bm.get('gcp-regions'); } catch (err) { return; }
      const list = document.getElementById('gcpRegionList');
      list.textContent = '';
      (r.regions || []).forEach((reg) => { const o = document.createElement('option'); o.value = reg.name; o.label = reg.display; list.append(o); });
    }

    async function loadTesting() {
      let s;
      try { s = await bm.get('status'); } catch (err) { setBadge(document.getElementById('githubBadge'), 'unavailable', 'err'); return; }
      bm.status = s;
      renderUpdateBanner();  // benchmarkle's platforms this appliance doesn't know
      const t = s.tools || {};
      bmText('bmTools', `Tools: PowerShell ${t.pwsh || 'missing'}, Azure CLI ${t.az || 'missing'}, AWS CLI ${t.aws || 'missing'}, Google Cloud CLI ${t.gcloud || 'missing'}, GitHub CLI ${t.gh || 'missing'}.`);
      bmText('bmRepo', s.repo + (s.ref && s.ref !== 'main' ? ` (${s.ref})` : ''));
      document.querySelectorAll('a[data-doc]').forEach((a) => {
        a.href = `https://github.com/${s.repo}/blob/${encodeURIComponent(s.ref || 'main')}/${a.dataset.doc}`;
      });
      const cl = s.claude || {};
      setBadge(document.getElementById('claudeBadge'),
        cl.configured ? `seat of ${cl.member || '?'} ${cl.hint}` + (cl.installed ? '' : ' (Claude Code not installed yet)') : 'not set',
        cl.configured ? (cl.installed ? 'ok' : 'err') : '');
      loadMcpTokens();
      setBadge(document.getElementById('githubBadge'), s.github.configured ? `signed in as ${s.github.login || '?'}` : 'not set', s.github.configured ? 'ok' : '');
      const env = s.environment;
      setBadge(document.getElementById('envBadge'), env.slug ? `environment ${env.slug}` : 'no environment', env.slug ? 'ok' : '');
      if (env.name && !document.getElementById('bmName').value) document.getElementById('bmName').value = env.name;
      const obuxEmail = document.getElementById('bmObuxEmail');
      if (env.obux_email && !obuxEmail.value) obuxEmail.value = env.obux_email;
      if (!env.obux_email && !obuxEmail.value && !obuxEmail.dataset.asked) {  // else the Google address of this session
        obuxEmail.dataset.asked = '1';
        fetch('/api/session/status', { cache: 'no-store' }).then((r) => r.ok ? r.json() : {})
          .then((st) => { if (st.email && !obuxEmail.value) obuxEmail.value = st.email; }).catch(() => {});
      }
      const pub = s.public;
      bmText('bmInfluxUrl', pub.source === 'ip' ? 'no public address yet' : pub.base_url);
      document.getElementById('envInfo').textContent =
        !s.github.configured ? 'Save a GitHub token above first.'
        : pub.source === 'ip' ? 'Do step 1 Public host name (or step 3 Certificates) first: runners and test VMs reach InfluxDB over the internet.'
        : env.slug ? `Environment ${env.slug} set up ${env.set_up}.` + (pub.tls_verify ? '' : ' Make sure the public address has a trusted certificate (step 3).')
        : '';

      // Each card on its own: an error in one must not stop the others or the refresh below
      const running = [renderAzure, renderAws, renderGcp, renderNutanix, renderVsphere, renderProxmox, renderRunner].map((render) => {
        try { return render(s); } catch (err) { console.error(`${render.name}:`, err); return false; }
      }).some(Boolean);
      bm.firstLoad = false;

      clearTimeout(bm.pollTimer);
      if (running) bm.pollTimer = setTimeout(loadTesting, 3000);
      showReadiness();
      if (s.github.configured && !bm.research.length) loadResearch();
      if (env.slug) loadRuns();
      if (s.github.configured && !bm.prsLoaded) { bm.prsLoaded = true; loadPrs(); }
    }

    // On-Prem Providers > Hypervisor connections > Nutanix CE: card and wizard (go-euc-benchmarkle nutanix-*).
    const ntx = { ctx: null, step: 1, conn: null, polling: false, timer: null, session: 0 };
    const NTX_STEP_OF = { Endpoint: 1, Port: 1, Insecure: 1, Username: 1, Password: 1, Cluster: 2, Subnet: 2, StorageContainer: 2,
                          IsoWs2022: 3, IsoWs2025: 3, IsoWin11: 3, VirtioIso: 3 };
    const NTX_ISOS = [['ws2022', 'Windows Server 2022', 'windows_server_2022'], ['ws2025', 'Windows Server 2025', 'windows_server_2025'],
                      ['win11', 'Windows 11', 'windows_11'], ['virtio', 'Nutanix VirtIO', 'nutanix_virtio']];
    const gb = (n) => (n === null || n === undefined) ? '?' : n >= 1e9 ? `${Math.round(n / 1e9)} GB` : `${Math.round(n / 1e6)} MB`;
    const ntxEl = (id) => document.getElementById(id);
    function kvRows(table, rows) {
      table.replaceChildren(...rows.map(([k, v]) => { const tr = document.createElement('tr'); const a = document.createElement('td'); const b = document.createElement('td'); a.textContent = k; b.textContent = v; tr.append(a, b); return tr; }));
      table.hidden = !rows.length;
    }
    function renderNutanix(s) {
      const n = s.nutanix;
      if (!n) return false;
      const badge = ntxEl('ntxBadge');
      const r = s.runner || {};
      const online = r.github && r.github.status === 'online';
      const setupRunning = n.setup.state === 'running', removeRunning = n.remove.state === 'running';
      followJob('ntxSetup', 'Nutanix CE setup', n.setup, null, bm.firstLoad, true);
      followJob('ntxRemove', 'Nutanix CE removal', n.remove, null, bm.firstLoad, true);
      if (!n.available) setBadge(badge, 'not in benchmarkle yet', '');
      else if (setupRunning) setBadge(badge, 'setting up...', '');
      else if (removeRunning) setBadge(badge, 'removing...', '');
      else if (n.ready && online) setBadge(badge, r.github.busy ? 'set up · runner busy' : 'set up · runner online', 'ok');
      else if (n.ready) setBadge(badge, r.registered ? 'set up · runner offline' : 'set up · no runner', 'err');
      else setBadge(badge, 'not set up', '');
      needsHint('ntxNeeds', !n.available ? `${n.unavailable_reason}: Nutanix CE appears here once benchmarkle's configured branch (${s.ref}) has it.`
        : !s.github.configured ? 'Do Setup step 5 GitHub access first (token, then Set up environment).'
        : !s.environment.slug ? 'Do Setup step 5 first: Set up environment (Setup.ps1 writes into that environment).'
        : (n.ready && !r.registered) ? 'Start the self-hosted runner under Setup step 5: it runs the Nutanix image builds and researches.'
        : (n.ready && !r.matches_environment) ? `The runner is registered for environment ${r.environment}, not ${s.environment.slug}: start it again under Setup step 5.`
        : (n.ready && !online && !setupRunning) ? 'The runner is offline: Nutanix image builds and researches wait in GitHub\'s queue until it is back (Setup step 5).'
        : '');
      const v = n.values || {};
      const isoName = (val) => !val ? '' : (val.match(/\/([^/]+\.iso)$/) || [null, val])[1];
      kvRows(ntxEl('ntxSummary'), n.ready || Object.keys(v).length ? [
        ['Prism Central', v.NUTANIX_ENDPOINT ? `${v.NUTANIX_ENDPOINT}:${v.NUTANIX_PORT || 9440}${v.NUTANIX_INSECURE === 'true' ? ' (self-signed)' : ''}, user ${v.NUTANIX_USERNAME || '?'}` : ''],
        ['Cluster / subnet', [v.NUTANIX_CLUSTER, v.NUTANIX_SUBNET].filter(Boolean).join(' / ')],
        ['Storage container', v.NUTANIX_STORAGE_CONTAINER || 'cluster default'],
        ['ISOs', ['NUTANIX_ISO_WS2022', 'NUTANIX_ISO_WS2025', 'NUTANIX_ISO_WIN11', 'NUTANIX_VIRTIO_ISO'].map((k) => isoName(v[k])).filter(Boolean).join(', ')],
      ].filter(([, val]) => val) : []);
      const runnerText = r.registered ? `Runs on ${r.name}: ${runnerState(r)}.` : '';
      ntxEl('ntxRunner').textContent = runnerText; ntxEl('ntxRunner').hidden = !runnerText;
      const can = n.available && s.github.configured && !!s.environment.slug;
      ntxEl('ntxWizardBtn').textContent = n.ready ? 'Change settings' : 'Set up Nutanix CE';
      ntxEl('ntxWizardBtn').disabled = !can || setupRunning || removeRunning;
      ntxEl('ntxRemoveBtn').hidden = !n.ready;
      ntxEl('ntxRemoveBtn').disabled = setupRunning || removeRunning;
      if (ntx.polling) ntxShowResult(n);
      return setupRunning || removeRunning;
    }

    function ntxError(text) { const e = ntxEl('ntxError'); e.textContent = text || ''; e.hidden = !text; }
    function ntxGo(step) {
      ntx.step = step;
      document.querySelectorAll('#ntxWizard section[data-step]').forEach((sec) => { sec.hidden = Number(sec.dataset.step) !== step; });
      document.querySelectorAll('#ntxWizard .wizard__steps li').forEach((li) => {
        const k = Number(li.dataset.step); li.classList.toggle('on', k === step); li.classList.toggle('done', k < step);
      });
      ntxEl('ntxBack').hidden = step === 1;
      ntxEl('ntxBack').disabled = false;
      ntxEl('ntxNext').hidden = false;
      ntxEl('ntxNext').disabled = false;
      ntxEl('ntxNext').textContent = { 1: 'Connect', 2: 'Next', 3: 'Next', 4: 'Run checks and save' }[step];
      if (step === 4) ntxReview();
      ntxError('');
    }
    function ntxOption(value, text, disabled) { const o = document.createElement('option'); o.value = value; o.textContent = text; o.disabled = !!disabled; return o; }
    function ntxFillCluster() {
      const c = ntx.ctx, saved = c.saved || {};
      const sel = ntxEl('ntxCluster');
      const keep = sel.value || saved.cluster;
      sel.replaceChildren(...c.clusters.map((cl) => ntxOption(cl.name, `${cl.name} (AOS ${cl.version || '?'})`)));
      if (c.clusters.some((cl) => cl.name === keep)) sel.value = keep;
      ntxFillForCluster();
    }
    function ntxFillForCluster() {
      const c = ntx.ctx, saved = c.saved || {};
      const cl = c.clusters.find((x) => x.name === ntxEl('ntxCluster').value) || c.clusters[0];
      ntxEl('ntxClusterInfo').textContent = cl ? [cl.free_memory_bytes != null ? `${gb(cl.free_memory_bytes)} memory free` : '',
        cl.threads ? `${cl.threads} CPU threads${cl.hosts ? ` on ${cl.hosts} host${cl.hosts > 1 ? 's' : ''}` : ''}` : ''].filter(Boolean).join(', ') : '';
      const subnets = c.subnets.filter((sn) => !sn.cluster_uuid || sn.cluster_uuid === cl.uuid);
      const sub = ntxEl('ntxSubnet'), keepSub = sub.value || saved.subnet;
      sub.replaceChildren(...(subnets.length ? subnets.map((sn) => ntxOption(sn.name,
        `${sn.name}${sn.ipam ? ' (Prism IPAM: its pool needs a free address per VM)' : ' (external DHCP)'}${sn.ambiguous ? ', name not unique: rename it in Prism' : ''}`, sn.ambiguous))
        : [ntxOption('', 'No subnet on this cluster', true)]));
      const firstOk = subnets.find((sn) => !sn.ambiguous && sn.name === keepSub) || subnets.find((sn) => !sn.ambiguous && !sn.ipam) || subnets.find((sn) => !sn.ambiguous);
      if (firstOk) sub.value = firstOk.name;
      const cont = ntxEl('ntxContainer'), keepCont = cont.dataset.touched ? cont.value : (saved.storage_container || '');
      const conts = c.containers.filter((x) => !x.cluster_uuid || x.cluster_uuid === cl.uuid);
      cont.replaceChildren(ntxOption('', 'Cluster default'), ...conts.map((x) => ntxOption(x.name, `${x.name}${x.free_bytes != null ? ` (${gb(x.free_bytes)} free)` : ''}`)));
      cont.value = conts.some((x) => x.name === keepCont) ? keepCont : '';
    }
    function ntxFillIsos() {
      const c = ntx.ctx, saved = (c.saved || {}).isos || {};
      const rows = NTX_ISOS.map(([key, label, slot]) => {
        const row = document.createElement('div'); row.className = 'iso-pick';
        const lab = document.createElement('label'); lab.htmlFor = `ntxIso_${key}`; lab.textContent = label;
        const sel = document.createElement('select'); sel.id = `ntxIso_${key}`; sel.dataset.key = key;
        const mine = c.appliance_isos[slot] || {};
        const opts = [];
        if (mine.present) opts.push(ntxOption('appliance', `This appliance: ${slot}.iso${mine.size ? ` (${gb(mine.size)})` : ''}`));
        else opts.push(ntxOption('appliance', `This appliance: ${slot}.iso (not added yet)`, true));
        c.iso_images.forEach((name) => opts.push(ntxOption(`image:${name}`, `Prism image: ${name}`)));
        if (key !== 'virtio') opts.push(ntxOption('none', 'None (no images of this version)'));
        sel.replaceChildren(...opts);
        const want = saved[key] ? (saved[key].kind === 'image' ? `image:${saved[key].name}` : saved[key].kind) : null;
        const guess = mine.present ? 'appliance'
          : key === 'virtio' ? (c.iso_images.find((n) => /virtio/i.test(n)) ? `image:${c.iso_images.find((n) => /virtio/i.test(n))}` : 'appliance')
          : 'none';
        const pick = [want, guess].find((v) => v && opts.some((o) => o.value === v && !o.disabled));
        if (pick) sel.value = pick;
        row.append(lab, sel);
        return row;
      });
      ntxEl('ntxIsos').replaceChildren(...rows);
      ntxEl('ntxAdmin').textContent = c.image_admin || 'goeucadmin';
    }
    function ntxIsoChoices() {
      const out = {};
      document.querySelectorAll('#ntxIsos select').forEach((sel) => {
        const v = sel.value || 'none';
        out[sel.dataset.key] = v.startsWith('image:') ? { kind: 'image', name: v.slice(6) } : { kind: v };
      });
      return out;
    }
    function ntxPayload() {
      return Object.assign({}, ntx.conn, { cluster: ntxEl('ntxCluster').value, subnet: ntxEl('ntxSubnet').value,
                                           storage_container: ntxEl('ntxContainer').value, isos: ntxIsoChoices() });
    }
    function ntxReview() {
      const p = ntxPayload(), c = ntx.ctx;
      const isoText = (k) => { const x = p.isos[k]; return x.kind === 'appliance' ? `this appliance (${NTX_ISOS.find((i) => i[0] === k)[2]}.iso)` : x.kind === 'image' ? `Prism image ${x.name}` : 'none'; };
      kvRows(ntxEl('ntxReview'), [
        ['Environment', c.environment],
        ['Prism Central', `${c.endpoint}:${c.port}${p.insecure ? ' (self-signed)' : ''}, user ${p.username}`],
        ['Cluster / subnet', `${p.cluster} / ${p.subnet}`],
        ['Storage container', p.storage_container || 'cluster default'],
        ...NTX_ISOS.map(([k, label]) => [label, isoText(k)]),
        ['Image failsafe admin', `${c.image_admin || 'goeucadmin'} with this appliance's login password`],
      ]);
      ntxEl('ntxSaveNote').textContent = `benchmarkle's Setup.ps1 runs in the runner image on this appliance: it checks Prism Central, the cluster, subnet, container, ISOs, the image admin and the runner's tools, and writes the variables and secrets of environment ${c.environment} only when every check passes. The first time builds the runner image (a few minutes).`;
      ntxEl('ntxProgress').hidden = true; ntxEl('ntxChecks').hidden = true;
    }
    function ntxShowResult(n) {
      const job = n.setup;
      const prog = ntxEl('ntxProgress');
      prog.hidden = false;
      prog.textContent = job.state === 'running' ? `Working: ${lastLine(job.log) || 'starting...'}`
        : job.state === 'succeeded' ? 'Done: Nutanix CE is set up for your environment.' + ((bm.status && bm.status.runner && bm.status.runner.registered) ? '' : ' Next: start the self-hosted runner under Setup step 5, which runs the Nutanix jobs.')
        : job.state === 'failed' ? `Stopped: ${lastLine(job.log) || 'see Activity'}` : '';
      const checks = n.checks || [];
      const list = ntxEl('ntxChecks');
      list.hidden = !checks.length || job.state === 'running';
      const order = { fail: 0, warn: 1, ok: 2 };
      list.replaceChildren(...checks.slice().sort((a, b) => order[a.status] - order[b.status]).map((c) => {
        const li = document.createElement('li'); li.className = c.status;
        const st = document.createElement('span'); st.className = 'st'; st.textContent = c.status === 'ok' ? '✓' : c.status === 'warn' ? '!' : '✕';
        const body = document.createElement('div');
        const what = document.createElement('div'); what.className = 'what'; what.textContent = c.title;
        const why = document.createElement('div'); why.className = 'why';
        why.textContent = (c.detail || '') + (c.status !== 'ok' && c.fix ? `${/[.!?)]$/.test(c.detail || '') ? '' : '.'} Fix: ${c.fix}.` : '');
        body.append(what, why);
        const step = c.status === 'fail' && (c.parameters || []).map((p) => NTX_STEP_OF[p]).find(Boolean);
        if (step) {
          const a = document.createElement('a'); a.href = '#'; a.textContent = `Change in step ${step}`;
          a.addEventListener('click', (e) => { e.preventDefault(); ntx.polling = false; ntxGo(step); });
          body.append(a);
        }
        li.append(st, body);
        return li;
      }));
      if (job.state === 'running') { ntxEl('ntxNext').disabled = true; ntxEl('ntxBack').disabled = true; return; }
      ntx.polling = false;
      clearTimeout(ntx.timer);
      ntxEl('ntxBack').disabled = false;
      if (job.state === 'succeeded') {
        ntxEl('ntxNext').hidden = true; ntxEl('ntxBack').hidden = true; ntxEl('ntxClose').textContent = 'Done';
        // Close by itself: the card shows the result and Activity the full output
        const session = ntx.session;
        setTimeout(() => { if (ntx.session === session && ntxEl('ntxWizard').open && !ntx.polling) ntxCloseWizard(); }, 4000);
      } else { ntxEl('ntxNext').disabled = false; ntxEl('ntxNext').textContent = 'Run checks again'; }
    }
    // While the wizard follows its setup job it asks for the status itself (every 3 seconds), independent of the page's refresh
    async function ntxWatch() {
      clearTimeout(ntx.timer);
      if (!ntx.polling || !ntxEl('ntxWizard').open) return;
      try {
        const s = await bm.get('status');
        if (s && s.nutanix) { bm.status = s; ntxShowResult(s.nutanix); }
      } catch (err) { /* try again on the next round */ }
      if (ntx.polling) ntx.timer = setTimeout(ntxWatch, 3000);
    }
    async function ntxNext() {
      ntxError('');
      const next = ntxEl('ntxNext');
      if (ntx.step === 1) {
        const conn = { endpoint: ntxEl('ntxEndpoint').value.trim(), username: ntxEl('ntxUser').value.trim(),
                       password: ntxEl('ntxPass').value, insecure: ntxEl('ntxInsecure').checked };
        if (!conn.endpoint || !conn.username || !conn.password) { ntxError('Enter the address, user name and password.'); return; }
        next.disabled = true; next.textContent = 'Connecting...';
        let r;
        try { r = await bm.call('nutanix-discover', conn); } catch (err) { r = { ok: false, message: String(err) }; }
        next.disabled = false; next.textContent = 'Connect';
        if (!r.ok) { ntxError(r.message || 'Could not read Prism Central.'); return; }
        ntx.ctx = r; ntx.conn = Object.assign(conn, { endpoint: r.endpoint, port: r.port });
        const vnote = { ok: '', newer: ` (newer than ${r.proven}, the version benchmarkle is proven on)`, older: ` (older than ${r.proven}, the version benchmarkle is proven on)`, unknown: '' }[r.version_note];
        ntxEl('ntxPcInfo').textContent = `Connected to Prism Central ${r.endpoint} ${r.version || ''}${vnote} as ${r.user}. ${r.notes.join(' ')}`;
        ntxEl('ntxContainer').dataset.touched = '';
        ntxFillCluster(); ntxFillIsos();
        ntxGo(2);
      } else if (ntx.step === 2) {
        if (!ntxEl('ntxSubnet').value) { ntxError('Pick a subnet: the cluster has none that benchmarkle can use.'); return; }
        ntxGo(3);
      } else if (ntx.step === 3) {
        const p = ntxIsoChoices();
        if (p.virtio.kind === 'none' || (p.virtio.kind === 'appliance' && !ntx.ctx.appliance_isos.nutanix_virtio?.present)) { ntxError('Pick the Nutanix VirtIO drivers: Windows setup needs them.'); return; }
        if (!['ws2022', 'ws2025', 'win11'].some((k) => p[k].kind !== 'none')) { ntxError('Pick at least one Windows version.'); return; }
        ntxGo(4);
      } else {
        if (ntx.polling) return;  // already following a setup
        next.disabled = true; ntxEl('ntxBack').disabled = true;
        const r = await runAction('Setting up Nutanix CE...', '/api/benchmarkle/nutanix-setup', {
          headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(ntxPayload())
        }, (res, payload) => payload.message || 'The setup could not start.', true);
        if (!r || !r.res.ok || !r.payload.ok) { ntxError((r && r.payload.message) || 'The setup could not start.'); next.disabled = false; ntxEl('ntxBack').disabled = false; return; }
        bm.jobs.ntxSetup = r.entry;
        ntx.polling = true;
        ntxEl('ntxChecks').hidden = true;
        ntxEl('ntxProgress').hidden = false; ntxEl('ntxProgress').textContent = 'Working: starting...';
        next.disabled = true; ntxEl('ntxBack').disabled = true;
        loadTesting();
        ntx.timer = setTimeout(ntxWatch, 3000);
      }
    }
    function ntxOpen() {
      const n = (bm.status && bm.status.nutanix) || {};
      const saved = n.saved || {};
      ntx.ctx = null; ntx.conn = null; ntx.polling = false; ntx.session += 1; clearTimeout(ntx.timer);
      ntxEl('ntxEndpoint').value = saved.endpoint ? `${saved.endpoint}${saved.port && saved.port !== '9440' ? ':' + saved.port : ''}` : '';
      ntxEl('ntxUser').value = saved.username || '';
      ntxEl('ntxPass').value = '';
      ntxEl('ntxInsecure').checked = saved.insecure !== false;
      ntxEl('ntxClose').textContent = 'Close';
      ntxGo(1);
      ntxEl('ntxWizard').showModal();
      (ntxEl('ntxEndpoint').value && ntxEl('ntxUser').value ? ntxEl('ntxPass') : ntxEl('ntxEndpoint')).focus();
    }
    function ntxCloseWizard() { ntx.polling = false; clearTimeout(ntx.timer); ntxEl('ntxPass').value = ''; if (ntx.conn) ntx.conn.password = ''; ntxEl('ntxWizard').close(); }
    ntxEl('ntxWizardBtn').addEventListener('click', ntxOpen);
    ntxEl('ntxClose').addEventListener('click', ntxCloseWizard);
    ntxEl('ntxWizard').addEventListener('cancel', () => { ntx.polling = false; ntxEl('ntxPass').value = ''; });
    ntxEl('ntxNext').addEventListener('click', ntxNext);
    ntxEl('ntxBack').addEventListener('click', () => { ntx.polling = false; ntxGo(Math.max(1, ntx.step - 1)); });
    ntxEl('ntxCluster').addEventListener('change', ntxFillForCluster);
    ntxEl('ntxContainer').addEventListener('change', (e) => { e.target.dataset.touched = '1'; });
    ntxEl('ntxPass').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); ntxNext(); } });
    ntxEl('ntxIsoLink').addEventListener('click', () => ntxCloseWizard());
    ntxEl('ntxRemoveBtn').addEventListener('click', async () => {
      const env = (bm.status && bm.status.environment.slug) || 'your environment';
      if (!confirm(`Remove the Nutanix settings (variables and secrets) of ${env} from GitHub? The runner, images, VMs and Terraform state stay as they are.`)) return;
      const r = await runAction('Removing Nutanix CE...', '/api/benchmarkle/nutanix-remove', null,
        (res, payload) => payload.message || 'The removal could not start.', true);
      if (r && r.res.ok && r.payload.ok) bm.jobs.ntxRemove = r.entry;
      loadTesting();
    });

    // Setup step 5 > Self-hosted runner (go-euc-benchmarkle runner-*).
    function runnerState(r) {
      const gh = r.github;
      return (gh ? (gh.status === 'online' ? (gh.busy ? 'online, running a job' : 'online, idle') : gh.status) : 'GitHub status unknown')
        + (r.container && r.container !== 'running' ? ` (container ${r.container})` : '');
    }
    // On-Prem Providers > Hypervisor connections > VMware vSphere: card and wizard (go-euc-benchmarkle vsphere-*).
    const vs = { ctx: null, step: 1, conn: null, polling: false, timer: null, session: 0 };
    const VS_STEP_OF = { Server: 1, Insecure: 1, User: 1, Password: 1, Datacenter: 2, EsxiHost: 2, Datastore: 2, Network: 2, Folder: 2,
                         IsoWs2022: 3, IsoWs2025: 3, IsoWin11: 3 };
    const VS_ISOS = [['ws2022', 'Windows Server 2022', 'windows_server_2022'], ['ws2025', 'Windows Server 2025', 'windows_server_2025'],
                     ['win11', 'Windows 11', 'windows_11']];
    const vsEl = (id) => document.getElementById(id);
    function renderVsphere(s) {
      const n = s.vsphere;
      if (!n) return false;
      const badge = vsEl('vsBadge');
      const r = s.runner || {};
      const online = r.github && r.github.status === 'online';
      const setupRunning = n.setup.state === 'running', removeRunning = n.remove.state === 'running';
      followJob('vsSetup', 'VMware vSphere setup', n.setup, null, bm.firstLoad, true);
      followJob('vsRemove', 'VMware vSphere removal', n.remove, null, bm.firstLoad, true);
      if (!n.available) setBadge(badge, 'not in benchmarkle yet', '');
      else if (setupRunning) setBadge(badge, 'setting up...', '');
      else if (removeRunning) setBadge(badge, 'removing...', '');
      else if (n.ready && online) setBadge(badge, r.github.busy ? 'set up · runner busy' : 'set up · runner online', 'ok');
      else if (n.ready) setBadge(badge, r.registered ? 'set up · runner offline' : 'set up · no runner', 'err');
      else setBadge(badge, 'not set up', '');
      needsHint('vsNeeds', !n.available ? `${n.unavailable_reason}: VMware vSphere appears here once benchmarkle's configured branch (${s.ref}) has it.`
        : !s.github.configured ? 'Do Setup step 5 GitHub access first (token, then Set up environment).'
        : !s.environment.slug ? 'Do Setup step 5 first: Set up environment (Setup.ps1 writes into that environment).'
        : (n.ready && !r.registered) ? 'Start the self-hosted runner under Setup step 5: it runs the vSphere template builds and researches.'
        : (n.ready && !r.matches_environment) ? `The runner is registered for environment ${r.environment}, not ${s.environment.slug}: start it again under Setup step 5.`
        : (n.ready && !online && !setupRunning) ? 'The runner is offline: vSphere template builds and researches wait in GitHub\'s queue until it is back (Setup step 5).'
        : '');
      const v = n.values || {};
      const isoName = (val) => !val ? '' : (val.match(/\/([^/]+\.iso)$/) || [null, val])[1];
      kvRows(vsEl('vsSummary'), n.ready || Object.keys(v).length ? [
        ['vCenter', v.VSPHERE_SERVER ? `${v.VSPHERE_SERVER}${v.VSPHERE_INSECURE === 'true' ? ' (self-signed)' : ''}, user ${v.VSPHERE_USER || '?'}` : ''],
        ['Datacenter / host', [v.VSPHERE_DATACENTER, v.VSPHERE_HOST].filter(Boolean).join(' / ')],
        ['Datastore / port group', [v.VSPHERE_DATASTORE, v.VSPHERE_NETWORK].filter(Boolean).join(' / ')],
        ['Folder', v.VSPHERE_FOLDER || (v.VSPHERE_SERVER ? 'benchmarkle' : '')],
        ['ISOs', ['VSPHERE_ISO_WS2022', 'VSPHERE_ISO_WS2025', 'VSPHERE_ISO_WIN11'].map((k) => isoName(v[k])).filter(Boolean).join(', ')],
      ].filter(([, val]) => val) : []);
      const runnerText = r.registered ? `Runs on ${r.name}: ${runnerState(r)}.` : '';
      vsEl('vsRunner').textContent = runnerText; vsEl('vsRunner').hidden = !runnerText;
      const can = n.available && s.github.configured && !!s.environment.slug;
      vsEl('vsWizardBtn').textContent = n.ready ? 'Change settings' : 'Set up VMware vSphere';
      vsEl('vsWizardBtn').disabled = !can || setupRunning || removeRunning;
      vsEl('vsRemoveBtn').hidden = !n.ready;
      vsEl('vsRemoveBtn').disabled = setupRunning || removeRunning;
      if (vs.polling) vsShowResult(n);
      return setupRunning || removeRunning;
    }
    function vsError(text) { const e = vsEl('vsError'); e.textContent = text || ''; e.hidden = !text; }
    function vsGo(step) {
      vs.step = step;
      document.querySelectorAll('#vsWizard section[data-step]').forEach((sec) => { sec.hidden = Number(sec.dataset.step) !== step; });
      document.querySelectorAll('#vsWizard .wizard__steps li').forEach((li) => {
        const k = Number(li.dataset.step); li.classList.toggle('on', k === step); li.classList.toggle('done', k < step);
      });
      vsEl('vsBack').hidden = step === 1;
      vsEl('vsBack').disabled = false;
      vsEl('vsNext').hidden = false;
      vsEl('vsNext').disabled = false;
      vsEl('vsNext').textContent = { 1: 'Connect', 2: 'Next', 3: 'Next', 4: 'Run checks and save' }[step];
      if (step === 4) vsReview();
      vsError('');
    }
    const vsDc = () => (vs.ctx.datacenters.find((d) => d.name === vsEl('vsDatacenter').value) || vs.ctx.datacenters[0]);
    const vsHostOf = () => (vsDc().hosts.find((h) => h.name === vsEl('vsHost').value) || vsDc().hosts[0]);
    function vsFillDatacenter() {
      const c = vs.ctx, saved = c.saved || {};
      const sel = vsEl('vsDatacenter'), keep = sel.value || saved.datacenter;
      sel.replaceChildren(...c.datacenters.map((d) => ntxOption(d.name, `${d.name} (${d.hosts.length} host${d.hosts.length === 1 ? '' : 's'})`)));
      if (c.datacenters.some((d) => d.name === keep)) sel.value = keep;
      vsFillHost();
    }
    function vsFillHost() {
      const c = vs.ctx, saved = c.saved || {}, dc = vsDc();
      const sel = vsEl('vsHost'), keep = sel.value || saved.host;
      const usable = (h) => h.state === 'CONNECTED' && h.power === 'POWERED_ON';
      sel.replaceChildren(...(dc.hosts.length ? dc.hosts.map((h) => ntxOption(h.name, `${h.name}${usable(h) ? '' : ` (${h.state.toLowerCase()}, ${h.power.toLowerCase().replace('_', ' ')})`}`, !usable(h)))
        : [ntxOption('', 'No host in this datacenter', true)]));
      const pick = dc.hosts.find((h) => usable(h) && h.name === keep) || dc.hosts.find(usable);
      if (pick) sel.value = pick.name;
      const folders = vsEl('vsFolders');
      folders.replaceChildren(...dc.folders.map((f) => ntxOption(f, f)));
      if (!vsEl('vsFolder').dataset.touched) vsEl('vsFolder').value = saved.folder || (dc.folders.includes('benchmarkle') ? 'benchmarkle' : 'benchmarkle');
      vsFillForHost();
    }
    function vsFillForHost() {
      const saved = vs.ctx.saved || {}, h = vsHostOf() || { datastores: [], networks: [] };
      const ds = vsEl('vsDatastore'), keepDs = ds.dataset.touched ? ds.value : saved.datastore;
      ds.replaceChildren(...(h.datastores.length ? h.datastores.map((d) => ntxOption(d.name, `${d.name} (${d.type}${d.free_bytes != null ? `, ${gb(d.free_bytes)} free` : ''})`))
        : [ntxOption('', 'No datastore on this host', true)]));
      const bigger = h.datastores.slice().sort((a, b) => (b.free_bytes || 0) - (a.free_bytes || 0))[0];
      ds.value = h.datastores.some((d) => d.name === keepDs) ? keepDs : (bigger ? bigger.name : '');
      const net = vsEl('vsNetwork'), keepNet = net.dataset.touched ? net.value : saved.network;
      net.replaceChildren(...(h.networks.length ? h.networks.map((n) => ntxOption(n, n)) : [ntxOption('', 'No port group on this host', true)]));
      net.value = h.networks.includes(keepNet) ? keepNet : (h.networks.includes('VM Network') ? 'VM Network' : (h.networks[0] || ''));
    }
    function vsFillIsos() {
      const c = vs.ctx, saved = (c.saved || {}).isos || {};
      const rows = VS_ISOS.map(([key, label, slot]) => {
        const row = document.createElement('div'); row.className = 'iso-pick';
        const lab = document.createElement('label'); lab.htmlFor = `vsIso_${key}`; lab.textContent = label;
        const box = document.createElement('div');
        const sel = document.createElement('select'); sel.id = `vsIso_${key}`; sel.dataset.key = key;
        const mine = c.appliance_isos[slot] || {};
        sel.replaceChildren(
          ntxOption('appliance', mine.present ? `This appliance: ${slot}.iso${mine.size ? ` (${gb(mine.size)})` : ''}` : `This appliance: ${slot}.iso (not added yet)`, !mine.present),
          ntxOption('datastore', 'A datastore path'),
          ntxOption('none', 'None (no templates of this version)'));
        const path = document.createElement('input'); path.type = 'text'; path.id = `vsIsoPath_${key}`; path.spellcheck = false;
        path.placeholder = `[${vsEl('vsDatastore').value || 'datastore1'}] iso/${slot}.iso`;
        const want = saved[key] ? saved[key].kind : null;
        sel.value = [want, mine.present ? 'appliance' : 'none'].find((v) => v && [...sel.options].some((o) => o.value === v && !o.disabled)) || 'none';
        path.value = (saved[key] && saved[key].path) || '';
        path.hidden = sel.value !== 'datastore';
        sel.addEventListener('change', () => { path.hidden = sel.value !== 'datastore'; if (!path.hidden) path.focus(); });
        box.append(sel, path);
        row.append(lab, box);
        return row;
      });
      vsEl('vsIsos').replaceChildren(...rows);
      vsEl('vsAdmin').textContent = c.image_admin || 'goeucadmin';
    }
    function vsIsoChoices() {
      const out = {};
      VS_ISOS.forEach(([key]) => {
        const kind = vsEl(`vsIso_${key}`).value || 'none';
        out[key] = kind === 'datastore' ? { kind, path: vsEl(`vsIsoPath_${key}`).value.trim() } : { kind };
      });
      return out;
    }
    function vsPayload() {
      return Object.assign({}, vs.conn, { datacenter: vsEl('vsDatacenter').value, host: vsEl('vsHost').value,
        datastore: vsEl('vsDatastore').value, network: vsEl('vsNetwork').value, folder: vsEl('vsFolder').value.trim() || 'benchmarkle',
        isos: vsIsoChoices() });
    }
    function vsReview() {
      const p = vsPayload(), c = vs.ctx;
      const isoText = (k) => { const x = p.isos[k]; return x.kind === 'appliance' ? `this appliance (${VS_ISOS.find((i) => i[0] === k)[2]}.iso)` : x.kind === 'datastore' ? x.path : 'none'; };
      kvRows(vsEl('vsReview'), [
        ['Environment', c.environment],
        ['vCenter', `${c.server}${p.insecure ? ' (self-signed)' : ''}, user ${p.username}`],
        ['Datacenter / host', `${p.datacenter} / ${p.host}`],
        ['Datastore / port group', `${p.datastore} / ${p.network}`],
        ['Folder', `${p.folder} (research VMs in ${p.folder}/research)`],
        ...VS_ISOS.map(([k, label]) => [label, isoText(k)]),
        ['Image failsafe admin', `${c.image_admin || 'goeucadmin'} with this appliance's login password`],
      ]);
      vsEl('vsSaveNote').textContent = `benchmarkle's Setup.ps1 runs in the runner image on this appliance: it checks vCenter, the account's privileges, the host, datastore, port group, folder and tags, the ISOs, the image admin and the runner's tools, creates the folder and tags when they are missing, and writes the variables and secrets of environment ${c.environment} only when every check passes. The first time builds the runner image (a few minutes).`;
      vsEl('vsProgress').hidden = true; vsEl('vsChecks').hidden = true;
    }
    function vsShowResult(n) {
      const job = n.setup;
      const prog = vsEl('vsProgress');
      prog.hidden = false;
      prog.textContent = job.state === 'running' ? `Working: ${lastLine(job.log) || 'starting...'}`
        : job.state === 'succeeded' ? 'Done: VMware vSphere is set up for your environment.' + ((bm.status && bm.status.runner && bm.status.runner.registered) ? '' : ' Next: start the self-hosted runner under Setup step 5, which runs the vSphere jobs.')
        : job.state === 'failed' ? `Stopped: ${lastLine(job.log) || 'see Activity'}` : '';
      const checks = n.checks || [];
      const list = vsEl('vsChecks');
      list.hidden = !checks.length || job.state === 'running';
      const order = { fail: 0, warn: 1, ok: 2 };
      list.replaceChildren(...checks.slice().sort((a, b) => order[a.status] - order[b.status]).map((c) => {
        const li = document.createElement('li'); li.className = c.status;
        const st = document.createElement('span'); st.className = 'st'; st.textContent = c.status === 'ok' ? '✓' : c.status === 'warn' ? '!' : '✕';
        const body = document.createElement('div');
        const what = document.createElement('div'); what.className = 'what'; what.textContent = c.title;
        const why = document.createElement('div'); why.className = 'why';
        why.textContent = (c.detail || '') + (c.status !== 'ok' && c.fix ? `${/[.!?)]$/.test(c.detail || '') ? '' : '.'} Fix: ${c.fix}.` : '');
        body.append(what, why);
        const step = c.status === 'fail' && (c.parameters || []).map((p) => VS_STEP_OF[p]).find(Boolean);
        if (step) {
          const a = document.createElement('a'); a.href = '#'; a.textContent = `Change in step ${step}`;
          a.addEventListener('click', (e) => { e.preventDefault(); vs.polling = false; vsGo(step); });
          body.append(a);
        }
        li.append(st, body);
        return li;
      }));
      if (job.state === 'running') { vsEl('vsNext').disabled = true; vsEl('vsBack').disabled = true; return; }
      vs.polling = false;
      clearTimeout(vs.timer);
      vsEl('vsBack').disabled = false;
      if (job.state === 'succeeded') {
        vsEl('vsNext').hidden = true; vsEl('vsBack').hidden = true; vsEl('vsClose').textContent = 'Done';
        const session = vs.session;
        setTimeout(() => { if (vs.session === session && vsEl('vsWizard').open && !vs.polling) vsCloseWizard(); }, 4000);
      } else { vsEl('vsNext').disabled = false; vsEl('vsNext').textContent = 'Run checks again'; }
    }
    async function vsWatch() {
      clearTimeout(vs.timer);
      if (!vs.polling || !vsEl('vsWizard').open) return;
      try {
        const s = await bm.get('status');
        if (s && s.vsphere) { bm.status = s; vsShowResult(s.vsphere); }
      } catch (err) { /* try again on the next round */ }
      if (vs.polling) vs.timer = setTimeout(vsWatch, 3000);
    }
    async function vsNext() {
      vsError('');
      const next = vsEl('vsNext');
      if (vs.step === 1) {
        const conn = { server: vsEl('vsServer').value.trim(), username: vsEl('vsUser').value.trim(),
                       password: vsEl('vsPass').value, insecure: vsEl('vsInsecure').checked };
        if (!conn.server || !conn.username || !conn.password) { vsError('Enter the address, user name and password.'); return; }
        next.disabled = true; next.textContent = 'Connecting...';
        let r;
        try { r = await bm.call('vsphere-discover', conn); } catch (err) { r = { ok: false, message: String(err) }; }
        next.disabled = false; next.textContent = 'Connect';
        if (!r.ok) { vsError(r.message || 'Could not read vCenter.'); return; }
        vs.ctx = r; vs.conn = Object.assign(conn, { server: r.server });
        vsEl('vsInfo').textContent = `Connected to ${r.version || 'vCenter'} at ${r.server} as ${r.user}.`;
        vsEl('vsDatastore').dataset.touched = ''; vsEl('vsNetwork').dataset.touched = ''; vsEl('vsFolder').dataset.touched = '';
        vsFillDatacenter(); vsFillIsos();
        vsGo(2);
      } else if (vs.step === 2) {
        if (!vsEl('vsHost').value || !vsEl('vsDatastore').value || !vsEl('vsNetwork').value) { vsError('Pick a connected host, a datastore and a port group.'); return; }
        if (/[\/\[\]]/.test(vsEl('vsFolder').value)) { vsError('The folder name can\'t contain / or brackets.'); return; }
        vsFillIsos();
        vsGo(3);
      } else if (vs.step === 3) {
        const p = vsIsoChoices();
        if (!Object.values(p).some((x) => x.kind !== 'none')) { vsError('Pick at least one Windows version.'); return; }
        const bad = Object.entries(p).find(([, x]) => x.kind === 'datastore' && !/^\[[^\[\]]+\] .+\.iso$/i.test(x.path));
        if (bad) { vsError('A datastore path looks like [datastore1] iso/windows_11.iso.'); return; }
        vsGo(4);
      } else {
        if (vs.polling) return;
        next.disabled = true; vsEl('vsBack').disabled = true;
        const r = await runAction('Setting up VMware vSphere...', '/api/benchmarkle/vsphere-setup', {
          headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(vsPayload())
        }, (res, payload) => payload.message || 'The setup could not start.', true);
        if (!r || !r.res.ok || !r.payload.ok) { vsError((r && r.payload.message) || 'The setup could not start.'); next.disabled = false; vsEl('vsBack').disabled = false; return; }
        bm.jobs.vsSetup = r.entry;
        vs.polling = true;
        vsEl('vsChecks').hidden = true;
        vsEl('vsProgress').hidden = false; vsEl('vsProgress').textContent = 'Working: starting...';
        next.disabled = true; vsEl('vsBack').disabled = true;
        loadTesting();
        vs.timer = setTimeout(vsWatch, 3000);
      }
    }
    function vsOpen() {
      const n = (bm.status && bm.status.vsphere) || {};
      const saved = n.saved || {};
      vs.ctx = null; vs.conn = null; vs.polling = false; vs.session += 1; clearTimeout(vs.timer);
      vsEl('vsServer').value = saved.server || '';
      vsEl('vsUser').value = saved.username || '';
      vsEl('vsPass').value = '';
      vsEl('vsInsecure').checked = saved.insecure !== false;
      vsEl('vsClose').textContent = 'Close';
      vsGo(1);
      vsEl('vsWizard').showModal();
      (vsEl('vsServer').value && vsEl('vsUser').value ? vsEl('vsPass') : vsEl('vsServer')).focus();
    }
    function vsCloseWizard() { vs.polling = false; clearTimeout(vs.timer); vsEl('vsPass').value = ''; if (vs.conn) vs.conn.password = ''; vsEl('vsWizard').close(); }
    vsEl('vsWizardBtn').addEventListener('click', vsOpen);
    vsEl('vsClose').addEventListener('click', vsCloseWizard);
    vsEl('vsWizard').addEventListener('cancel', () => { vs.polling = false; vsEl('vsPass').value = ''; });
    vsEl('vsNext').addEventListener('click', vsNext);
    vsEl('vsBack').addEventListener('click', () => { vs.polling = false; vsGo(Math.max(1, vs.step - 1)); });
    vsEl('vsDatacenter').addEventListener('change', vsFillHost);
    vsEl('vsHost').addEventListener('change', vsFillForHost);
    vsEl('vsDatastore').addEventListener('change', (e) => { e.target.dataset.touched = '1'; });
    vsEl('vsNetwork').addEventListener('change', (e) => { e.target.dataset.touched = '1'; });
    vsEl('vsFolder').addEventListener('input', (e) => { e.target.dataset.touched = '1'; });
    vsEl('vsPass').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); vsNext(); } });
    vsEl('vsIsoLink').addEventListener('click', () => vsCloseWizard());
    vsEl('vsRemoveBtn').addEventListener('click', async () => {
      const env = (bm.status && bm.status.environment.slug) || 'your environment';
      if (!confirm(`Remove the vSphere settings (variables and secrets) of ${env} from GitHub? The runner, templates, VMs, folder, tags and Terraform state stay as they are.`)) return;
      const r = await runAction('Removing VMware vSphere...', '/api/benchmarkle/vsphere-remove', null,
        (res, payload) => payload.message || 'The removal could not start.', true);
      if (r && r.res.ok && r.payload.ok) bm.jobs.vsRemove = r.entry;
      loadTesting();
    });

    // Appliance release: the update banner, Maintenance > Appliance release, and the in-place update
    // (go-euc-release.py, /api/appliance-release); Maintenance > Scheduled updates (go-euc-update-schedule.py).
    const rel = { status: null, entry: null, timer: null };
    const relEl = (id) => document.getElementById(id);
    const relName = (r) => !r || !r.release ? 'a build without a release stamp' : r.release === 'dev' ? 'a development build' : r.release;
    function renderUpdateBanner() {
      const s = rel.status, st = (typeof bm !== 'undefined' && bm.status) || {};
      const missing = st.unsupported_platforms || [];
      const banner = relEl('updateBanner');
      const newer = !!(s && s.update_available);
      const running = !!(s && s.job && s.job.state === 'running');
      if (!newer && !missing.length && !running) { banner.hidden = true; return; }
      const parts = [];
      if (running) parts.push(`The appliance is updating to ${s.job.tag || 'the latest release'}: follow it in Activity. The page may stop answering for a moment while services restart.`);
      else {
        if (newer) parts.push(`Appliance release ${s.latest.tag} is available (this appliance runs ${relName(s.installed)}).`);
        if (missing.length) parts.push(`benchmarkle (${st.ref || 'main'}) supports ${missing.map((m) => m.name).join(', ')}, which this appliance doesn't know yet${newer ? '' : ', and no appliance release has it yet'}.`);
        parts.push('Testing and the Research Builder may not work as expected until the appliance is updated.');
      }
      relEl('updateBannerText').textContent = parts.join(' ');
      relEl('updateBannerBtn').hidden = !newer || running;
      const notes = relEl('updateBannerNotes');
      notes.hidden = !(s && s.latest && s.latest.url && newer); if (!notes.hidden) notes.href = s.latest.url;
      banner.hidden = false;
    }
    function renderRelease() {
      const s = rel.status;
      if (!s) return;
      const inst = s.installed || {}, lat = s.latest || {};
      setBadge(relEl('relBadge'), s.job && s.job.state === 'running' ? 'updating...' : s.update_available ? `${lat.tag} available` : inst.release ? 'up to date' : 'unknown', s.update_available ? 'err' : inst.release ? 'ok' : '');
      kvRows(relEl('relSummary'), [
        ['This appliance', `${relName(inst)}${inst.commit ? ` (${inst.commit.slice(0, 7)})` : ''}${inst.installed ? `, since ${inst.installed.slice(0, 10)}` : ''}`],
        ['Latest release', lat.tag ? `${lat.tag}, ${(lat.published || '').slice(0, 10)}` : (lat.error || 'unknown')],
      ]);
      relEl('relUpdateBtn').hidden = !s.update_available;
      relEl('relNotes').hidden = !lat.url; if (lat.url) relEl('relNotes').href = lat.url;
      renderUpdateBanner();
    }
    async function loadRelease(check) {
      try {
        const r = check ? await fetch('/api/appliance-release/check', { method: 'POST' }) : await fetch('/api/appliance-release', { cache: 'no-store' });
        const s = await r.json();
        if (s && s.ok !== false) rel.status = s;
      } catch (err) { /* the appliance may be restarting a service */ }
      renderRelease();
      followRelease();
    }
    function followRelease() {
      const job = rel.status && rel.status.job;
      if (!job || job.state === 'none') return;
      if (job.state === 'running' && (!rel.entry || !rel.entry.running)) rel.entry = act.add(`Appliance update to ${job.tag || 'the latest release'}`, true);
      if (!rel.entry || !rel.entry.running) return;
      rel.entry.output(job.log || '');
      if (job.state === 'running') {
        rel.entry.status(lastLine(job.log) || 'Running...');
        clearTimeout(rel.timer); rel.timer = setTimeout(() => loadRelease(false), 5000);
      } else {
        const ok = job.state === 'succeeded';
        rel.entry.finish(ok, ok ? `${job.message} Reload the page to use it.` : job.message || 'The update failed.');
        if (ok) { relEl('updateBannerText').textContent = `${job.message} Reload the page to use it.`; relEl('updateBanner').hidden = false; relEl('updateBannerBtn').hidden = true; }
      }
    }
    async function startReleaseUpdate() {
      const s = rel.status || {};
      const tag = (s.latest || {}).tag || 'the latest release';
      if (!confirm(`Update the appliance to ${tag}? It runs the full update first (Ubuntu packages, containers, dashboards, Telegraf), then installs the release's scripts and pages and restarts the appliance's services. It takes a while; the page may stop answering for a moment. Every replaced file is backed up and put back if a step fails. Best not while a research is running.`)) return;
      const r = await runAction(`Updating the appliance to ${tag}...`, '/api/appliance-release/install', {}, (res, p) => p.message || 'The update could not start.', true);
      if (r && r.res.ok && r.payload.ok) { rel.entry = r.entry; setTimeout(() => loadRelease(false), 3000); }
    }
    relEl('updateBannerBtn').addEventListener('click', startReleaseUpdate);
    relEl('relUpdateBtn').addEventListener('click', startReleaseUpdate);
    relEl('relCheckBtn').addEventListener('click', () => loadRelease(true));
    loadRelease(false);

    const sched = { status: null };
    function schedFields() {
      const f = relEl('schedFreq').value;
      relEl('schedWeekdayRow').hidden = f !== 'weekly';
      relEl('schedMonthdayRow').hidden = f !== 'monthly';
    }
    function renderSchedule() {
      const s = sched.status;
      if (!s) return;
      const sc = s.schedule;
      setBadge(relEl('schedBadge'), sc.enabled ? 'on' : 'off', sc.enabled ? 'ok' : '');
      relEl('schedEnabled').checked = sc.enabled;
      relEl('schedFreq').value = sc.frequency;
      relEl('schedWeekday').value = (s.days || []).includes(sc.day) ? sc.day : 'sun';
      relEl('schedMonthday').value = /^\d+$/.test(sc.day || '') ? sc.day : '1';
      relEl('schedStart').value = sc.start; relEl('schedEnd').value = sc.end;
      relEl('schedReboot').checked = sc.reboot;
      schedFields();
      const last = s.last;
      const when = (iso) => iso ? new Date(iso).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : '';
      kvRows(relEl('schedSummary'), [
        sc.enabled ? ['Next update', s.next_run ? `${when(s.next_run)} (a random moment in the first half of the window)` : 'not scheduled'] : null,
        last ? ['Last run', `${when(last.finished || last.started)}: ${last.message || last.state}`] : null,
        s.reboot_pending ? ['Restart', 'an OS update is waiting for a restart'] : null,
        !sc.enabled && s.legacy_timer ? ['Daily container update', 'on (the older timer; a schedule replaces it)'] : null,
      ].filter(Boolean));
      relEl('schedTz').textContent = s.timezone ? `Times are the appliance's local time (${s.timezone}).` : '';
    }
    async function loadSchedule() {
      try { const s = await (await fetch('/api/update-schedule', { cache: 'no-store' })).json(); if (s && s.ok !== false) sched.status = s; } catch (err) { /* ignore */ }
      renderSchedule();
    }
    relEl('schedFreq').addEventListener('change', schedFields);
    relEl('schedForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const f = relEl('schedFreq').value;
      const body = { enabled: relEl('schedEnabled').checked, frequency: f, day: f === 'weekly' ? relEl('schedWeekday').value : f === 'monthly' ? relEl('schedMonthday').value : '',
                     start: relEl('schedStart').value, end: relEl('schedEnd').value, reboot: relEl('schedReboot').checked };
      const r = await runAction('Saving the update schedule...', '/api/update-schedule', { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) },
        (res, p) => p.message || (res.ok ? 'Saved.' : 'Could not save the schedule.'));
      if (r && r.payload && r.payload.ok !== false) sched.status = r.payload;
      renderSchedule();
    });
    loadSchedule();

    // Maintenance > Security scan (go-euc-security-scan.py, /api/security-scan): the last scan, and its Activity entry.
    const scan = { status: null, entry: null, timer: null, shown: '', before: '' };
    const scanEl = (id) => document.getElementById(id);
    const scanCount = (c) => c.total ? `${c.total} (${c.fixable} with a fix)` : '0';
    function renderScan() {
      const s = scan.status;
      if (!s) return;
      const last = s.last, t = (last && last.totals) || null;
      const when = (iso) => iso ? new Date(iso).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : '';
      if (s.running) setBadge(scanEl('scanBadge'), 'scanning...', '');
      else if (!last) setBadge(scanEl('scanBadge'), 'not scanned yet', '');
      else if (last.state === 'failed') setBadge(scanEl('scanBadge'), 'scan failed', 'err');
      else if (t.critical_fixable) setBadge(scanEl('scanBadge'), `${t.critical_fixable} critical with a fix`, 'err');
      else if ((t.eol || []).length) setBadge(scanEl('scanBadge'), 'end-of-life OS', 'err');
      else setBadge(scanEl('scanBadge'), t.critical ? `${t.critical} critical, no fix yet` : 'no critical findings', 'ok');
      kvRows(scanEl('scanSummary'), [
        last ? ['Last scan', `${when(last.finished || last.started)}: ${last.message || last.state}`] : null,
        last && last.trivy ? ['Scanner', `Trivy ${last.trivy}${last.db_updated ? `, vulnerability database of ${when(last.db_updated + 'Z')}` : ''}`] : null,
        s.enabled ? ['Next scan', s.next_run ? when(s.next_run) : 'within a day'] : ['Daily scan', 'off'],
      ].filter(Boolean));
      scanEl('scanEnabled').checked = !!s.enabled;
      const images = (last && last.images) || [];
      const body = scanEl('scanTable').querySelector('tbody');
      body.replaceChildren(...images.map((i) => {
        const tr = document.createElement('tr');
        const cell = (text, bad) => { const td = document.createElement('td'); td.textContent = text; if (bad) td.className = 'bad'; return td; };
        if (i.error) { tr.append(cell(i.image), cell(i.containers.join(', ')), cell(`not scanned: ${i.error}`, true)); tr.lastChild.colSpan = 4; return tr; }
        const c = i.counts, ml = { total: c.MEDIUM.total + c.LOW.total, fixable: c.MEDIUM.fixable + c.LOW.fixable };
        tr.append(cell(i.image), cell(i.containers.join(', ')), cell(scanCount(c.CRITICAL), c.CRITICAL.fixable > 0),
          cell(scanCount(c.HIGH)), cell(scanCount(ml)), cell(`${i.os || 'none'}${i.os_eol ? ' (end of life)' : ''}`, i.os_eol));
        return tr;
      }));
      scanEl('scanTable').hidden = !images.length;
      scanEl('scanFindings').replaceChildren(...images.filter((i) => (i.findings || []).length).map((i) => {
        const d = document.createElement('details');
        const sum = document.createElement('summary');
        sum.textContent = `${i.image}: critical and high findings`;
        const ul = document.createElement('ul');
        i.findings.forEach((f) => {
          const li = document.createElement('li');
          li.append(f.url ? link(f.url, f.id) : f.id, ` ${f.severity.toLowerCase()} · ${f.package} ${f.installed}`);
          const fix = document.createElement('span');
          fix.textContent = `${f.fixed ? ` → fixed in ${f.fixed}` : ' · no fix yet'}${f.title ? ` · ${f.title}` : ''}`;
          li.append(fix); ul.append(li);
        });
        if (i.more) { const li = document.createElement('li'); li.textContent = `and ${i.more} more`; ul.append(li); }
        d.append(sum, ul); return d;
      }));
    }
    function scanOutcome(last) {
      const ok = last.state === 'succeeded';
      return [ok, last.message || (ok ? 'Done.' : 'The scan failed.')];
    }
    function followScan(firstLoad) {
      const s = scan.status;
      if (!s) return;
      if (s.running) {
        if (!scan.entry || !scan.entry.running) scan.entry = act.add('Security scan', true);
        scan.entry.output(s.log || '').status(lastLine(s.log) || 'Scanning...');
        clearTimeout(scan.timer); scan.timer = setTimeout(() => loadScan(false), 5000);
        return;
      }
      const last = s.last;
      if (!last || !last.finished) return;
      if (scan.entry && scan.entry.running) {
        if (last.finished === scan.before) { clearTimeout(scan.timer); scan.timer = setTimeout(() => loadScan(false), 3000); return; }  // not started yet
        scan.entry.finish(...scanOutcome(last)); scan.shown = last.finished; return;
      }
      // A scan that ran without this page (the daily one): its result in Activity, once, unless cleared since.
      const cleared = activityClearedAt();
      if (firstLoad && scan.shown !== last.finished && !(cleared && Date.parse(last.finished) <= cleared)) {
        scan.shown = last.finished;
        const e = act.add('Security scan', true);
        e.finish(...scanOutcome(last));
        const at = new Date(last.finished), ms = at - new Date(last.started || last.finished);
        e.timeEl.textContent = `${at.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })} · ${fmtElapsed(ms)}`;
      }
    }
    async function loadScan(firstLoad) {
      try { const s = await (await fetch('/api/security-scan', { cache: 'no-store' })).json(); if (s && s.ok !== false) scan.status = s; } catch (err) { /* ignore */ }
      renderScan();
      followScan(firstLoad);
    }
    scanEl('scanBtn').addEventListener('click', async () => {
      scan.before = (scan.status && scan.status.last && scan.status.last.finished) || '';
      const r = await runAction('Security scan...', '/api/security-scan/start', null, (res, p) => p.message || 'The scan could not start.', true);
      if (r && r.res.ok && r.payload.ok) { scan.entry = r.entry; setTimeout(() => loadScan(false), 2000); }
    });
    scanEl('scanEnabled').addEventListener('change', async (e) => {
      const r = await runAction(e.target.checked ? 'Turning the daily security scan on...' : 'Turning the daily security scan off...', '/api/security-scan',
        { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: e.target.checked }) },
        (res, p) => p.message || (res.ok ? 'Saved.' : 'Could not save.'));
      if (r && r.payload && r.payload.ok !== false) scan.status = r.payload;
      renderScan();
    });
    loadScan(true);

    // Maintenance > Containers (go-euc-containers.py, /api/containers) and Backups (go-euc-backup.py, /api/backups).
    // Updates, restore points, exports and restores run as one background job at a time; Activity follows it.
    const maint = { ctr: null, bk: null, entry: null, timer: null, shownJob: '', shownCtr: '', before: '' };
    const mEl = (id) => document.getElementById(id);
    const mWhen = (iso) => iso ? new Date(iso).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : '';
    const mSize = (n) => (n === null || n === undefined) ? '?' : n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : n >= 1e6 ? `${Math.round(n / 1e6)} MB` : `${Math.max(1, Math.round(n / 1e3))} KB`;
    const mParts = { influxdb: 'InfluxDB', grafana: 'Grafana', portainer: 'Portainer' };
    function mCell(lines, cls) {
      const td = document.createElement('td');
      [].concat(lines).filter(Boolean).forEach((text, n) => {
        const div = document.createElement('div'); div.textContent = text; if (n) div.className = 'sub'; td.append(div);
      });
      if (cls) td.className = cls;
      return td;
    }
    function mButton(text, onClick, disabled, title) {
      const b = document.createElement('button'); b.type = 'button'; b.className = 'small'; b.textContent = text;
      b.disabled = !!disabled; if (title) b.title = title; b.addEventListener('click', onClick); return b;
    }
    function mBusy() { return !!(maint.bk && maint.bk.job && maint.bk.job.running); }
    function renderContainers() {
      const s = maint.ctr;
      if (!s) return;
      const last = s.last, busy = mBusy(), job = (maint.bk && maint.bk.job) || {};
      const avail = s.images.filter((i) => i.update).length;
      if (busy && job.action === 'update') setBadge(mEl('ctrBadge'), 'updating...', '');
      else if (last && last.state === 'failed') setBadge(mEl('ctrBadge'), 'needs attention', 'err');
      else if (avail) setBadge(mEl('ctrBadge'), `${avail} update${avail > 1 ? 's' : ''} available`, '');
      else if (last && last.state === 'attention') setBadge(mEl('ctrBadge'), 'rolled back', 'err');
      else setBadge(mEl('ctrBadge'), s.checked ? 'up to date' : 'not checked yet', s.checked ? 'ok' : '');
      kvRows(mEl('ctrSummary'), [
        ['Last update', last ? `${mWhen(last.finished)}: ${last.message}` : 'none yet'],
        last && last.restore_point ? ['Restore point', last.restore_point] : null,
        ['Last check', s.checked ? mWhen(s.checked) : 'not yet'],
      ].filter(Boolean));
      mEl('ctrTable').querySelector('tbody').replaceChildren(...s.images.map((i) => {
        const tr = document.createElement('tr');
        const to = i.target && i.target !== i.ref ? `→ ${i.target.split(':').pop()}` : 'a newer image';
        const upd = i.update ? to : i.skipped ? 'skips a version that was rolled back' : i.note ? i.note : (s.checked ? 'up to date' : '');
        tr.append(mCell(i.name), mCell(i.line), mCell([i.version, i.ref]), mCell(i.state, i.state === 'running' || i.state === 'not set up' ? '' : 'bad'),
          mCell(upd, i.skipped ? 'bad' : ''));
        return tr;
      }));
      mEl('ctrTable').hidden = !s.images.length;
      mEl('ctrUpdateBtn').disabled = mEl('ctrCheckBtn').disabled = busy;
    }
    function bkHolds(b) {
      if (b.kind === 'restore-point') {
        const p = b.parts || {};
        const data = Object.keys(p).map((k) => `${mParts[k] || k} ${mSize(p[k].data)}`).join(', ');
        const versions = Object.values(b.images || {}).map((i) => `${i.name} ${i.version}`).join(', ');
        return [data || 'no data', (b.buckets || []).length ? `Buckets: ${b.buckets.join(', ')}` : '',
          versions ? `Versions: ${versions}` : '', b.release ? `Appliance ${b.release}${b.files ? ', with its files of before that release' : ''}` : '',
          b.note ? `(${b.note})` : ''];
      }
      if (b.kind === 'export') {
        if (b.unreadable) return ['Not readable'];
        const pts = (b.buckets || []).map((x) => `${x.name} (${Number(x.points).toLocaleString()} points)`).join(', ');
        return [`From ${b.source || 'another appliance'}`, pts ? `Buckets: ${pts}` : 'No buckets', b.grafana ? 'With Grafana' : ''];
      }
      return [b.branch ? `Files from before a branch install (${b.release})` : `Appliance files of ${b.release || 'an earlier release'}`];
    }
    function renderBackups() {
      const s = maint.bk;
      if (!s) return;
      const busy = mBusy(), list = s.backups || [];
      const points = list.filter((b) => b.kind === 'restore-point');
      setBadge(mEl('bkBadge'), busy ? `${s.job.title || 'working'}...` : points.length ? `newest restore point ${mWhen(points[0].created)}` : 'no restore point yet',
        busy ? '' : points.length ? 'ok' : '');
      kvRows(mEl('bkSummary'), [
        ['Disk', `${mSize(s.disk.free)} free of ${mSize(s.disk.total)}`],
        ['Backups use', `${mSize(s.used)} (${list.length} backup${list.length === 1 ? '' : 's'})`],
        ['Data now', `${mSize(s.data_size)} (InfluxDB, Grafana, Portainer)`],
      ]);
      mEl('bkTable').querySelector('tbody').replaceChildren(...list.map((b) => {
        const tr = document.createElement('tr');
        const kind = b.kind === 'restore-point' ? ['Restore point', b.reason_text] : b.kind === 'export' ? ['Export'] : ['Appliance files'];
        const actions = mCell([], 'actions');
        actions.append(mButton('Download', () => bkDownload(b), busy));
        if (b.kind === 'restore-point') actions.append(mButton('Restore', () => bkRestore(b), busy || !b.this_appliance, b.this_appliance ? '' : 'Made on another appliance'));
        else if (b.kind === 'export') actions.append(mButton('Import', () => bkRestore(b), busy || b.unreadable));
        else actions.append(mButton('Put back', () => bkRestore(b), busy));
        actions.append(mButton('Delete', () => bkDelete(b), busy));
        tr.append(mCell(mWhen(b.created)), mCell(kind), mCell(bkHolds(b)), mCell(mSize(b.size)), actions);
        return tr;
      }));
      mEl('bkTable').hidden = !list.length;
      ['bkCreateBtn', 'bkExportBtn', 'bkUploadBtn'].forEach((id) => { mEl(id).disabled = busy; });
    }
    function mStamp(e, started, finished) {
      const at = new Date(finished), ms = at - new Date(started || finished);
      e.timeEl.textContent = `${at.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })} · ${fmtElapsed(ms)}`;
    }
    function followMaint(firstLoad) {
      const job = maint.bk && maint.bk.job;
      if (!job) return;
      if (job.running) {
        if (!maint.entry || !maint.entry.running) maint.entry = act.add(job.title || 'Maintenance', true);
        maint.entry.output(job.log || '').status(lastLine(job.log) || 'Working...');
        clearTimeout(maint.timer); maint.timer = setTimeout(() => loadMaint(false, true), 3000);
        return;
      }
      if (maint.entry && maint.entry.running) {
        if ((job.started || '') === maint.before) { clearTimeout(maint.timer); maint.timer = setTimeout(() => loadMaint(false, true), 2000); return; }
        maint.entry.output(job.log || '').finish(job.state === 'succeeded', job.message || '');
        maint.shownJob = job.finished || '';
        loadMaint(false);
        return;
      }
      // Finished without this page (or before it was opened): once in Activity, unless cleared since.
      const cleared = activityClearedAt();
      if (firstLoad && job.finished && maint.shownJob !== job.finished && !(cleared && Date.parse(job.finished) <= cleared)) {
        maint.shownJob = job.finished;
        const e = act.add(job.title || 'Maintenance', true);
        e.output(job.log || '').finish(job.state === 'succeeded', job.message || '');
        mStamp(e, job.started, job.finished);
      }
      // A container update that the full update or the schedule ran.
      const last = maint.ctr && maint.ctr.last;
      const viaJob = job.action === 'update' && job.started && last && last.started >= job.started && last.started <= (job.finished || last.started);
      if (firstLoad && last && last.finished && !viaJob && maint.shownCtr !== last.finished && !(cleared && Date.parse(last.finished) <= cleared)) {
        maint.shownCtr = last.finished;
        const e = act.add('Container update', true);
        e.finish(last.state === 'succeeded', last.message || '');
        mStamp(e, last.started, last.finished);
      }
    }
    async function loadMaint(firstLoad, jobOnly) {
      const get = async (url) => { try { const r = await (await fetch(url, { cache: 'no-store' })).json(); return r && r.ok !== false ? r : null; } catch (err) { return null; } };
      const [bk, ctr] = await Promise.all([get('/api/backups'), jobOnly ? Promise.resolve(null) : get('/api/containers')]);
      if (bk) maint.bk = bk;
      if (ctr) maint.ctr = ctr;
      if (!maint.bk) setBadge(mEl('bkBadge'), 'unknown', 'err');
      if (!maint.ctr) setBadge(mEl('ctrBadge'), 'unknown', 'err');
      renderBackups();
      renderContainers();
      followMaint(firstLoad);
    }
    async function startMaint(label, url, body) {
      maint.before = (maint.bk && maint.bk.job && maint.bk.job.started) || '';
      const r = await runAction(label, url, body ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : null,
        (res, p) => p.message || 'It could not start.', true);
      if (r && r.res.ok && r.payload.ok) { maint.entry = r.entry; setTimeout(() => loadMaint(false, true), 1500); }
      else loadMaint(false);
    }
    function bkDownload(b) {
      const e = act.add(`Download ${b.id}`, true);
      const a = document.createElement('a'); a.href = `/api/backups/download?id=${encodeURIComponent(b.id)}`; a.download = '';
      document.body.append(a); a.click(); a.remove();
      e.finish(true, `Started in your browser (${mSize(b.size)}). The file holds the appliance's data and passwords: keep it private.`);
    }
    function bkRestore(b) {
      const body = { id: b.id };
      let label;
      if (b.kind === 'restore-point') {
        if (!confirm(`Restore the restore point of ${mWhen(b.created)}?\n\nThe InfluxDB, Grafana and Portainer data go back to that moment: what was written since is lost. A restore point of how things are now is made first, so this can be undone.`)) return;
        if (Object.keys(b.images || {}).length || b.files) {
          body.data_only = !confirm(`Also put the container versions back to those of then${b.files ? ', and the appliance files to those of before that release' : ''}?\n\nOK: data and versions, exactly as they were (the newer versions are then skipped until a newer one comes out). Cancel: only the data; the containers stay on their current versions.`);
        }
        label = body.data_only ? 'Restoring the data...' : 'Restoring...';
      } else if (b.kind === 'export') {
        if (!confirm(`Import the export from ${b.source || 'another appliance'}?\n\nIts points are written into this appliance's buckets of the same name (created when missing), and its collector settings are restored. Importing twice is harmless.`)) return;
        body.with_grafana = !!b.grafana && confirm('Also replace this appliance\'s Grafana (users, dashboards made in Grafana) with the one in the export?\n\nCancel keeps this appliance\'s Grafana.');
        label = 'Importing the export...';
      } else {
        if (!confirm(`Put back the appliance files of ${b.branch ? 'before that branch install' : b.release || 'that release'}?\n\nThe appliance's scripts and page go back to that version; its data and containers stay as they are. Its services restart: reload the page in a minute.`)) return;
        label = 'Putting back the appliance files...';
      }
      startMaint(label, '/api/backups/restore', body);
    }
    async function bkDelete(b) {
      if (!confirm(`Delete ${b.kind === 'restore-point' ? 'the restore point' : b.kind === 'export' ? 'the export' : 'the appliance files'} of ${mWhen(b.created)}? This can't be undone.`)) return;
      await runAction('Deleting a backup...', '/api/backups/delete', { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: b.id }) },
        (res, p) => p.message || 'Could not delete it.');
      loadMaint(false);
    }
    async function bkUpload(file) {
      const entry = act.add(`Uploading ${file.name}`);
      const post = async (url, body, raw) => (await fetch(url, { method: 'POST', headers: { 'Content-Type': raw ? 'application/octet-stream' : 'application/json' }, body })).json();
      let start;
      try { start = await post('/api/backups/upload/start', JSON.stringify({ name: file.name, size: file.size })); } catch (err) { start = { ok: false, message: String(err) }; }
      if (!start.ok) { entry.finish(false, start.message || 'The upload could not start.'); return; }
      const CHUNK = 16 * 1024 * 1024;
      let offset = 0;
      try {
        while (offset < file.size) {
          let body = null;
          for (let attempt = 0; ; attempt++) {
            try { body = await post(`/api/backups/upload?offset=${offset}`, file.slice(offset, Math.min(offset + CHUNK, file.size)), true); } catch (err) { body = null; }
            if (body && (body.ok || typeof body.offset === 'number')) break;
            if (body && body.message && !body.ok) throw new Error(body.message);
            if (attempt >= 5) throw new Error('the connection keeps failing');
            entry.status(`Connection lost, retrying in ${3 * (attempt + 1)}s...`);
            await new Promise((r) => setTimeout(r, 3000 * (attempt + 1)));
          }
          offset = body.offset;
          entry.status(`${Math.floor(100 * offset / file.size)}% of ${mSize(file.size)}`);
          entry.progress(offset / file.size);
        }
      } catch (err) {
        entry.finish(false, `Upload stopped: ${err.message || err}. Upload the file again.`);
        return;
      }
      entry.status('Checking the file...');
      let done;
      try { done = await post('/api/backups/upload/finish', '{}'); } catch (err) { done = { ok: false, message: String(err) }; }
      entry.finish(!!done.ok, done.message || 'The file could not be checked.');
      loadMaint(false);
    }
    mEl('ctrUpdateBtn').addEventListener('click', () => {
      if (!confirm('Update the containers now?\n\nA restore point is made first. Each container that has a newer image restarts on it (a few seconds each); one that doesn\'t come back is rolled back.')) return;
      startMaint('Updating the containers...', '/api/containers/update');
    });
    mEl('ctrCheckBtn').addEventListener('click', async () => {
      const r = await runAction('Checking Docker Hub for container updates...', '/api/containers/check', null, (res, p) => {
        if (!res.ok || p.ok === false) return p.message || 'The check failed.';
        const n = (p.images || []).filter((i) => i.update).length;
        return n ? `${n} container${n > 1 ? 's have' : ' has'} a newer image: Update containers.` : 'Every container is on the newest image of its line.';
      });
      if (r && r.payload && r.payload.ok !== false && r.payload.images) maint.ctr = r.payload;
      renderContainers();
    });
    mEl('bkCreateBtn').addEventListener('click', () => startMaint('Making a restore point...', '/api/backups/create', { kind: 'restore-point' }));
    mEl('bkExportBtn').addEventListener('click', () => startMaint('Exporting for a new appliance...', '/api/backups/create', { kind: 'export' }));
    mEl('bkUploadBtn').addEventListener('click', () => mEl('bkFile').click());
    mEl('bkFile').addEventListener('change', (e) => { const f = e.target.files[0]; e.target.value = ''; if (f) bkUpload(f); });
    loadMaint(true);

    // Setup > Internal networks: the appliance's own subnets (information) and the extra ones (APPLIANCE_EXTRA_LOCAL_SUBNETS).
    const subnets = { extra: [] };
    async function saveSubnets(list, start) {
      await runAction(start, '/api/local-subnets', { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ extra: list.join(' ') }) },
        (res, p) => p.message || (res.ok ? 'Saved.' : 'Could not save the networks.'));
      loadSubnets();
    }
    async function loadSubnets() {
      let s = null;
      try { s = await (await fetch('/api/local-subnets', { cache: 'no-store' })).json(); } catch (err) { s = null; }
      if (!s || s.ok === false) { setBadge(document.getElementById('subnetsBadge'), 'unknown', 'err'); return; }
      subnets.extra = s.extra;
      setBadge(document.getElementById('subnetsBadge'), s.extra.length ? `${s.own.length + s.extra.length} networks` : 'own network only', 'ok');
      const table = document.getElementById('subnetsOwn');
      const row = (name, value, removable) => {
        const tr = document.createElement('tr'); const a = document.createElement('td'); const b = document.createElement('td');
        a.textContent = name; b.textContent = value;
        if (removable) {
          const btn = document.createElement('button'); btn.type = 'button'; btn.className = 'small'; btn.textContent = 'Remove';
          btn.style.marginLeft = '10px';
          btn.addEventListener('click', () => {
            if (!confirm(`Stop trusting ${value}? Machines there then need the login for /config.txt, and people there Continue with Google.`)) return;
            saveSubnets(subnets.extra.filter((x) => x !== value), `Removing ${value} from the internal networks...`);
          });
          b.append(btn);
        }
        tr.append(a, b); return tr;
      };
      table.replaceChildren(row('This appliance\'s network', s.own.join(', ') || 'none found', false),
        ...s.extra.map((x) => row('Also trusted', x, true)));
      table.hidden = false;
    }
    document.getElementById('subnetsForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const input = document.getElementById('subnetsExtra');
      const add = input.value.trim().split(/[\s,;]+/).filter(Boolean);
      if (!add.length) return;
      if (!confirm(`Trust ${add.join(', ')} as internal? Anyone on these networks can read every appliance password in /config.txt without a login, and the appliance password works there.`)) return;
      input.value = '';
      saveSubnets([...subnets.extra, ...add.filter((x) => !subnets.extra.includes(x))], 'Adding to the internal networks...');
    });
    loadSubnets();

    // Setup > Network: DHCP or a static address (go-euc-change-ip --try through /api/network). A change waits for a
    // confirmation; this page sends it as soon as it loads at the new address (or keeps reaching the same one).
    const netEl = (id) => document.getElementById(id);
    let netFilled = false, netTimer = null;
    function netShowStatic() { netEl('netStatic').hidden = !netEl('netModeStatic').checked; }
    async function confirmNetwork() {
      try {
        const r = await (await fetch('/api/network/confirm', { method: 'POST', cache: 'no-store' })).json();
        if (r.confirmed) {
          netEl('netInfo').textContent = 'The new network settings work and are kept.';
          act.add('Network change kept').finish(true, 'The new settings work.');
        }
      } catch (err) { /* not reachable (yet): try again on the next poll */ }
    }
    async function loadNetwork() {
      clearTimeout(netTimer);
      let s = null;
      try { s = await (await fetch('/api/network', { cache: 'no-store' })).json(); } catch (err) { s = null; }
      if (!s || s.ok === false) {
        setBadge(netEl('netBadge'), 'unknown', 'err');
        netTimer = setTimeout(loadNetwork, 5000);
        return;
      }
      const p = s.pending;
      setBadge(netEl('netBadge'), p ? 'change waiting' : (s.mode === 'dhcp' ? 'DHCP' : 'static'), p ? '' : 'ok');
      kvRows(netEl('netNow'), [
        ['Address', s.address || 'none'],
        ['Gateway', s.gateway || 'none'],
        ['DNS', (s.dns || []).join(', ') || 'none'],
        ['Interface', `${s.iface || '?'}${s.mac ? ` (MAC ${s.mac})` : ''}`],
      ]);
      if (!netFilled) {
        netFilled = true;
        netEl(s.mode === 'static' ? 'netModeStatic' : 'netModeDhcp').checked = true;
        netEl('netAddress').value = s.address || '';
        netEl('netGateway').value = s.gateway || '';
        netEl('netDns').value = (s.dns || []).join(', ');
        netShowStatic();
      }
      if (p && p.applied) await confirmNetwork();
      else if (p) netEl('netInfo').textContent = 'Applying the network change...';
      else if (s.configured && s.configured !== s.mode) netEl('netInfo').textContent = `The saved settings say ${s.configured === 'dhcp' ? 'DHCP' : 'a static address'}, but the appliance uses ${s.mode === 'dhcp' ? 'DHCP' : 'a static address'}: Apply once to make them match.`;
      if (p) netTimer = setTimeout(loadNetwork, 3000);
    }
    netEl('netModeDhcp').addEventListener('change', netShowStatic);
    netEl('netModeStatic').addEventListener('change', netShowStatic);
    netEl('netForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const mode = netEl('netModeStatic').checked ? 'static' : 'dhcp';
      const body = mode === 'static'
        ? { mode, address: netEl('netAddress').value.trim(), gateway: netEl('netGateway').value.trim(), dns: netEl('netDns').value.trim() }
        : { mode };
      const what = mode === 'static' ? `the static address ${body.address}` : 'DHCP';
      if (!confirm(`Switch the appliance to ${what}? If the address changes, open the new one within 5 minutes and sign in; otherwise it goes back to its current settings.`)) return;
      const entry = act.add(`Switching the network to ${what}`);
      let r = null;
      try { r = await (await fetch('/api/network', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })).json(); } catch (err) { r = null; }
      if (!r || r.ok === false) { entry.finish(false, (r && r.message) || 'Could not change the network.'); return; }
      if (!r.changed) { entry.finish(true, r.message || 'Nothing to change.'); return; }
      const info = netEl('netInfo');
      info.replaceChildren();
      if (r.url && !r.same_address) {
        const a = document.createElement('a'); a.href = r.url; a.textContent = r.url.replace(/#.*$/, '');
        info.append('Open ', a, ' within 5 minutes and sign in, so the appliance keeps the new address.');
        entry.finish(true, `Open ${r.url.replace(/#.*$/, '')} within 5 minutes.`);
      } else if (r.url) {
        info.textContent = 'The address stays the same: this page confirms the change by itself in a moment.';
        entry.finish(true, 'Applying: confirmed by this page once it is live.');
      } else {
        info.textContent = 'The appliance asks DHCP for an address. If it gets a new one, the VM console shows it: open it within 5 minutes and sign in. If it keeps this one, this page confirms the change by itself.';
        entry.finish(true, 'Applying: confirmed by this page once it is live.');
      }
      netTimer = setTimeout(loadNetwork, 5000);
    });
    loadNetwork();

    // Setup > Access > GO-EUC tunnel (go-euc-tunnel.py, /api/tunnel): set up with a GO-EUC member's Google sign-in
    // through the relay, which comes back to /api/tunnel/callback and lands here (?tunnel=ok|failed#tunnelCard).
    const tunEl = (id) => document.getElementById(id);
    let tunTimer = null;
    let tunAccessDirty = false;  // the owner is editing the access choice: a refresh doesn't overwrite it
    async function loadTunnel() {
      clearTimeout(tunTimer);
      let s = null;
      try { s = await (await fetch('/api/tunnel', { cache: 'no-store' })).json(); } catch (err) { s = null; }
      const info = tunEl('tunnelInfo');
      if (!s || s.ok === false) {
        setBadge(tunEl('tunnelBadge'), 'unavailable', 'err');
        info.textContent = (s && s.message) || 'Not available on this appliance.';
        tunEl('tunnelStartBtn').disabled = true;
        return;
      }
      const connected = s.on && s.running && s.connections > 0;
      if (!s.on) setBadge(tunEl('tunnelBadge'), 'off', '');
      else if (connected) setBadge(tunEl('tunnelBadge'), 'on', 'ok');
      else if (s.running) setBadge(tunEl('tunnelBadge'), 'connecting...', '');
      else setBadge(tunEl('tunnelBadge'), 'stopped', 'err');
      tunEl('tunnelLinkLine').hidden = !s.on;
      tunEl('tunnelLink').href = s.url || '#';
      tunEl('tunnelLink').textContent = (s.url || '').replace(/\/$/, '');
      kvRows(tunEl('tunnelNow'), s.on ? [
        ['Set up by', s.email || 'unknown'],
        ['Since', s.since ? new Date(s.since).toLocaleString() : 'unknown'],
        ['cloudflared', s.running ? `running, ${s.connections} connection${s.connections === 1 ? '' : 's'} to Cloudflare` : 'not running'],
      ] : []);
      const access = s.access || { mode: 'owner', allow: [], owner: '' };
      tunEl('tunnelAccessForm').hidden = !s.on;
      if (!tunAccessDirty) {
        tunEl('tunnelOwner').textContent = access.owner ? `the owner (${access.owner})` : 'the person who set it up';
        document.querySelectorAll('input[name="tunnelAccess"]').forEach((r) => { r.checked = r.value === access.mode; });
        tunEl('tunnelAllow').value = (access.allow || []).join(', ');
        tunEl('tunnelAllowPart').hidden = access.mode !== 'list';
      }
      if (s.last && s.last.ok === false) info.textContent = s.last.message || 'Setting up the tunnel didn\'t work.';
      else if (s.on && !s.running) info.textContent = 'cloudflared isn\'t running: Set up again, or Remove.';
      else if (s.on && !connected) info.textContent = 'Connecting to Cloudflare: this takes up to a minute.';
      else if (s.on) info.textContent = 'Open the address and sign in with Continue with Google.';
      else info.textContent = '';
      tunEl('tunnelStartBtn').hidden = s.on && s.running;
      tunEl('tunnelStartBtn').textContent = s.on ? 'Set up again' : 'Set up with Google';
      tunEl('tunnelRemoveBtn').hidden = !s.on;
      if (s.on && !connected) tunTimer = setTimeout(loadTunnel, 5000);
    }
    tunEl('tunnelStartBtn').addEventListener('click', async () => {
      if (!confirm('Set up a GO-EUC tunnel? You sign in with your GO-EUC Google account; the appliance then gets https://<your first name>.go-euc.com, and a tunnel you set up elsewhere moves here.')) return;
      const entry = act.add('Setting up the GO-EUC tunnel');
      let r = null;
      try { r = await (await fetch('/api/tunnel/start', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ origin: location.origin }) })).json(); } catch (err) { r = null; }
      if (!r || r.ok === false || !r.url) { entry.finish(false, (r && r.message) || 'Could not start.'); return; }
      entry.finish(true, 'Signing in with Google...');
      location.href = r.url;
    });
    tunEl('tunnelAccessForm').addEventListener('input', () => {
      tunAccessDirty = true;
      const mode = (document.querySelector('input[name="tunnelAccess"]:checked') || {}).value;
      tunEl('tunnelAllowPart').hidden = mode !== 'list';
    });
    tunEl('tunnelAccessForm').addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const mode = (document.querySelector('input[name="tunnelAccess"]:checked') || {}).value || 'owner';
      const allow = tunEl('tunnelAllow').value.split(/[\s,;]+/).filter(Boolean);
      const { res } = await runAction('Saving who can open the tunnel...', '/api/tunnel/access',
        { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ mode, allow }) },
        (r, p) => p.message || (r.ok ? 'Saved.' : 'Could not save it.'));
      if (res && res.ok) { tunAccessDirty = false; loadTunnel(); }
    });
    tunEl('tunnelRemoveBtn').addEventListener('click', async () => {
      if (!confirm('Remove the GO-EUC tunnel? Its address stops working right away.')) return;
      await runAction('Removing the GO-EUC tunnel...', '/api/tunnel/remove', {}, (res, p) => p.message || (res.ok ? 'Removed.' : 'Could not remove it.'));
      loadTunnel();
    });
    (() => {
      const q = new URLSearchParams(location.search);
      const t = q.get('tunnel');
      if (!t) return;
      const entry = act.add('GO-EUC tunnel');
      if (t === 'ok') entry.finish(true, 'Set up: Cloudflare connects within a minute.');
      else entry.finish(false, ({
        cancelled: 'You cancelled the Google sign-in.',
        google: 'Google didn\'t complete the sign-in: try again.',
        unverified: 'Google didn\'t confirm that account.',
        'not-member': 'Only GO-EUC members (go-euc.com Google accounts) can set up a GO-EUC tunnel.',
        expired: 'That took too long, or started in another browser: try again.',
        note: 'The relay\'s answer wasn\'t valid for this appliance.',
      })[q.get('why')] || 'Setting up the tunnel didn\'t work: see the GO-EUC tunnel card.');
      history.replaceState(null, '', location.pathname + location.hash);
    })();
    loadTunnel();

    // On-Prem Providers > Hypervisor connections > Proxmox VE: card and wizard (go-euc-benchmarkle proxmox-*).
    const pve = { ctx: null, step: 1, conn: null, polling: false, timer: null, session: 0 };
    const PVE_STEP_OF = { Endpoint: 1, Insecure: 1, RootUsername: 1, RootPassword: 1, CreateToken: 1, ApiTokenId: 1, ApiToken: 1,
                          Node: 2, Storage: 2, IsoStorage: 2, Bridge: 2, Vlan: 2, IsoWs2022: 3, IsoWs2025: 3, IsoWin11: 3, VirtioIso: 3 };
    const PVE_ISOS = [['ws2022', 'Windows Server 2022', 'windows_server_2022'], ['ws2025', 'Windows Server 2025', 'windows_server_2025'],
                      ['win11', 'Windows 11', 'windows_11'], ['virtio', 'virtio-win drivers', '']];
    const pveEl = (id) => document.getElementById(id);
    function renderProxmox(s) {
      const n = s.proxmox;
      if (!n) return false;
      const badge = pveEl('pveBadge');
      const r = s.runner || {};
      const online = r.github && r.github.status === 'online';
      const setupRunning = n.setup.state === 'running', removeRunning = n.remove.state === 'running';
      followJob('pveSetup', 'Proxmox VE setup', n.setup, null, bm.firstLoad, true);
      followJob('pveRemove', 'Proxmox VE removal', n.remove, null, bm.firstLoad, true);
      if (!n.available) setBadge(badge, 'not in benchmarkle yet', '');
      else if (setupRunning) setBadge(badge, 'setting up...', '');
      else if (removeRunning) setBadge(badge, 'removing...', '');
      else if (n.ready && online) setBadge(badge, r.github.busy ? 'set up · runner busy' : 'set up · runner online', 'ok');
      else if (n.ready) setBadge(badge, r.registered ? 'set up · runner offline' : 'set up · no runner', 'err');
      else setBadge(badge, 'not set up', '');
      needsHint('pveNeeds', !n.available ? `${n.unavailable_reason}: Proxmox VE appears here once benchmarkle's configured branch (${s.ref}) has it.`
        : !s.github.configured ? 'Do Setup step 5 GitHub access first (token, then Set up environment).'
        : !s.environment.slug ? 'Do Setup step 5 first: Set up environment (Setup.ps1 writes into that environment).'
        : (n.ready && !r.registered) ? 'Start the self-hosted runner under Setup step 5: it runs the Proxmox VE template builds and researches.'
        : (n.ready && !r.matches_environment) ? `The runner is registered for environment ${r.environment}, not ${s.environment.slug}: start it again under Setup step 5.`
        : (n.ready && !online && !setupRunning) ? 'The runner is offline: Proxmox VE template builds and researches wait in GitHub\'s queue until it is back (Setup step 5).'
        : '');
      const v = n.values || {};
      const isoName = (val) => !val ? '' : (val.match(/[/:]([^/:]+\.iso)$/) || [null, val])[1];
      kvRows(pveEl('pveSummary'), n.ready || Object.keys(v).length ? [
        ['Proxmox VE', v.PROXMOX_ENDPOINT ? `${v.PROXMOX_ENDPOINT}${v.PROXMOX_INSECURE === 'true' ? ' (self-signed)' : ''}, token ${v.PROXMOX_API_TOKEN_ID || '?'}` : ''],
        ['Node / bridge', [v.PROXMOX_NODE, v.PROXMOX_BRIDGE + (v.PROXMOX_VLAN ? ` (VLAN ${v.PROXMOX_VLAN})` : '')].filter((x) => x && x !== 'undefined').join(' / ')],
        ['Storage / ISO storage', [v.PROXMOX_STORAGE, v.PROXMOX_ISO_STORAGE].filter(Boolean).join(' / ')],
        ['ISOs', ['PROXMOX_ISO_WS2022', 'PROXMOX_ISO_WS2025', 'PROXMOX_ISO_WIN11', 'PROXMOX_VIRTIO_ISO'].map((k) => isoName(v[k])).filter(Boolean).join(', ')],
      ].filter(([, val]) => val) : []);
      const runnerText = r.registered ? `Runs on ${r.name}: ${runnerState(r)}.` : '';
      pveEl('pveRunner').textContent = runnerText; pveEl('pveRunner').hidden = !runnerText;
      const can = n.available && s.github.configured && !!s.environment.slug;
      pveEl('pveWizardBtn').textContent = n.ready ? 'Change settings' : 'Set up Proxmox VE';
      pveEl('pveWizardBtn').disabled = !can || setupRunning || removeRunning;
      pveEl('pveRemoveBtn').hidden = !n.ready;
      pveEl('pveRemoveBtn').disabled = setupRunning || removeRunning;
      if (pve.polling) pveShowResult(n);
      return setupRunning || removeRunning;
    }
    function pveError(text) { const e = pveEl('pveError'); e.textContent = text || ''; e.hidden = !text; }
    function pveGo(step) {
      pve.step = step;
      document.querySelectorAll('#pveWizard section[data-step]').forEach((sec) => { sec.hidden = Number(sec.dataset.step) !== step; });
      document.querySelectorAll('#pveWizard .wizard__steps li').forEach((li) => {
        const k = Number(li.dataset.step); li.classList.toggle('on', k === step); li.classList.toggle('done', k < step);
      });
      pveEl('pveBack').hidden = step === 1;
      pveEl('pveBack').disabled = false;
      pveEl('pveNext').hidden = false;
      pveEl('pveNext').disabled = false;
      pveEl('pveNext').textContent = { 1: 'Connect', 2: 'Next', 3: 'Next', 4: 'Run checks and save' }[step];
      if (step === 4) pveReview();
      pveError('');
    }
    const pveNode = () => (pve.ctx.nodes.find((x) => x.name === pveEl('pveNode').value) || pve.ctx.nodes.find((x) => x.status === 'online'));
    function pveFillNode() {
      const c = pve.ctx, saved = c.saved || {};
      const sel = pveEl('pveNode'), keep = sel.value || saved.node;
      sel.replaceChildren(...c.nodes.map((x) => ntxOption(x.name, `${x.name}${x.status === 'online' ? ` (${x.cpus} CPUs, ${gb(x.free_memory_bytes)} memory free)` : ` (${x.status})`}`, x.status !== 'online')));
      const pick = c.nodes.find((x) => x.status === 'online' && x.name === keep) || c.nodes.find((x) => x.status === 'online');
      if (pick) sel.value = pick.name;
      pveFillForNode();
    }
    function pveFillForNode() {
      const saved = pve.ctx.saved || {}, node = pveNode() || { storages: [], bridges: [] };
      const fill = (id, list, keep, empty) => {
        const sel = pveEl(id), want = sel.dataset.touched ? sel.value : keep;
        sel.replaceChildren(...(list.length ? list.map((x) => ntxOption(x.name, `${x.name} (${x.type}${x.shared ? ', shared' : ''}${x.free_bytes != null ? `, ${gb(x.free_bytes)} free` : ''})`))
          : [ntxOption('', empty, true)]));
        const bigger = list.slice().sort((a, b) => (b.free_bytes || 0) - (a.free_bytes || 0))[0];
        sel.value = list.some((x) => x.name === want) ? want : (bigger ? bigger.name : '');
      };
      fill('pveStorage', node.storages.filter((x) => x.images), saved.storage, 'No storage for VM disks on this node');
      fill('pveIsoStorage', node.storages.filter((x) => x.iso), saved.iso_storage, 'No storage for ISOs on this node');
      const br = pveEl('pveBridge'), keepBr = br.dataset.touched ? br.value : saved.bridge;
      br.replaceChildren(...(node.bridges.length ? node.bridges.map((b) => ntxOption(b, b)) : [ntxOption('', 'No bridge on this node', true)]));
      br.value = node.bridges.includes(keepBr) ? keepBr : (node.bridges.includes('vmbr0') ? 'vmbr0' : (node.bridges[0] || ''));
      pveEl('pveNodeInfo').textContent = 'Builds the templates, and runs every research that doesn\'t name a node of its own.';
    }
    function pveFillIsos() {
      const c = pve.ctx, saved = (c.saved || {}).isos || {};
      const rows = PVE_ISOS.map(([key, label, slot]) => {
        const row = document.createElement('div'); row.className = 'iso-pick';
        const lab = document.createElement('label'); lab.htmlFor = `pveIso_${key}`; lab.textContent = label;
        const box = document.createElement('div');
        const sel = document.createElement('select'); sel.id = `pveIso_${key}`; sel.dataset.key = key;
        const mine = slot ? (c.appliance_isos[slot] || {}) : {};
        const opts = slot
          ? [ntxOption('appliance', mine.present ? `This appliance: ${slot}.iso${mine.size ? ` (${gb(mine.size)})` : ''}` : `This appliance: ${slot}.iso (not added yet)`, !mine.present),
             ntxOption('volume', 'A volume on the node'), ntxOption('none', 'None (no templates of this version)')]
          : [ntxOption('fedora', 'Fedora virtio-win (stable), downloaded by the node'), ntxOption('volume', 'A volume on the node')];
        sel.replaceChildren(...opts);
        const path = document.createElement('input'); path.type = 'text'; path.id = `pveIsoPath_${key}`; path.spellcheck = false;
        path.placeholder = `${pveEl('pveIsoStorage').value || 'local'}:iso/${slot || 'virtio-win'}.iso`;
        const want = saved[key] ? saved[key].kind : null;
        const def = slot ? (mine.present ? 'appliance' : 'none') : 'fedora';
        sel.value = [want, def].find((x) => x && [...sel.options].some((o) => o.value === x && !o.disabled)) || def;
        path.value = (saved[key] && saved[key].path) || '';
        path.hidden = sel.value !== 'volume';
        sel.addEventListener('change', () => { path.hidden = sel.value !== 'volume'; if (!path.hidden) path.focus(); });
        box.append(sel, path);
        row.append(lab, box);
        return row;
      });
      pveEl('pveIsos').replaceChildren(...rows);
      pveEl('pveAdmin').textContent = c.image_admin || 'goeucadmin';
    }
    function pveIsoChoices() {
      const out = {};
      PVE_ISOS.forEach(([key]) => {
        const kind = pveEl(`pveIso_${key}`).value || 'none';
        out[key] = kind === 'volume' ? { kind, path: pveEl(`pveIsoPath_${key}`).value.trim() } : { kind };
      });
      return out;
    }
    function pvePayload() {
      return Object.assign({}, pve.conn, { node: pveEl('pveNode').value, storage: pveEl('pveStorage').value,
        iso_storage: pveEl('pveIsoStorage').value, bridge: pveEl('pveBridge').value, vlan: pveEl('pveVlan').value.trim(), isos: pveIsoChoices() });
    }
    function pveReview() {
      const p = pvePayload(), c = pve.ctx;
      const isoText = (k) => { const x = p.isos[k]; const slot = PVE_ISOS.find((i) => i[0] === k)[2]; return x.kind === 'appliance' ? `this appliance (${slot}.iso)` : x.kind === 'volume' ? x.path : x.kind === 'fedora' ? 'Fedora virtio-win (stable)' : 'none'; };
      kvRows(pveEl('pveReview'), [
        ['Environment', c.environment],
        ['Proxmox VE', `${c.endpoint}${p.insecure ? ' (self-signed)' : ''}, ${c.cluster ? `cluster ${c.cluster}, ` : ''}version ${c.version}`],
        ['Node / bridge', `${p.node} / ${p.bridge}${p.vlan ? ` (VLAN ${p.vlan})` : ''}`],
        ['Storage / ISO storage', `${p.storage} / ${p.iso_storage}`],
        ...PVE_ISOS.map(([k, label]) => [label, isoText(k)]),
        ['Tokens', 'benchmarkle@pve!benchmarkle (GitHub), goeuc-monitor@pve!appliance (read-only, this appliance)'],
        ['Image failsafe admin', `${c.image_admin || 'goeucadmin'} with this appliance's login password`],
      ]);
      pveEl('pveSaveNote').textContent = `benchmarkle's Setup.ps1 runs in the runner image on this appliance: it makes the benchmarkle@pve user, role and token, checks the node, storages, bridge, ISOs, the image admin and the runner's tools, has the node download the ISOs (several minutes), and writes the variables and secrets of environment ${c.environment} only when every check passes. Monitoring starts with the read-only token.`;
      pveEl('pveProgress').hidden = true; pveEl('pveChecks').hidden = true;
    }
    function pveShowResult(n) {
      const job = n.setup;
      const prog = pveEl('pveProgress');
      prog.hidden = false;
      prog.textContent = job.state === 'running' ? `Working: ${lastLine(job.log) || 'starting...'}`
        : job.state === 'succeeded' ? 'Done: Proxmox VE is set up for your environment.' + ((bm.status && bm.status.runner && bm.status.runner.registered) ? '' : ' Next: start the self-hosted runner under Setup step 5, which runs the Proxmox VE jobs.')
        : job.state === 'failed' ? `Stopped: ${lastLine(job.log) || 'see Activity'}` : '';
      const checks = n.checks || [];
      const list = pveEl('pveChecks');
      list.hidden = !checks.length || job.state === 'running';
      const order = { fail: 0, warn: 1, ok: 2 };
      list.replaceChildren(...checks.slice().sort((a, b) => order[a.status] - order[b.status]).map((c) => {
        const li = document.createElement('li'); li.className = c.status;
        const st = document.createElement('span'); st.className = 'st'; st.textContent = c.status === 'ok' ? '✓' : c.status === 'warn' ? '!' : '✕';
        const body = document.createElement('div');
        const what = document.createElement('div'); what.className = 'what'; what.textContent = c.title;
        const why = document.createElement('div'); why.className = 'why';
        why.textContent = (c.detail || '') + (c.status !== 'ok' && c.fix ? `${/[.!?)]$/.test(c.detail || '') ? '' : '.'} Fix: ${c.fix}.` : '');
        body.append(what, why);
        const step = c.status === 'fail' && (c.parameters || []).map((p) => PVE_STEP_OF[p]).find(Boolean);
        if (step) {
          const a = document.createElement('a'); a.href = '#'; a.textContent = `Change in step ${step}`;
          a.addEventListener('click', (e) => { e.preventDefault(); pve.polling = false; pveGo(step); });
          body.append(a);
        }
        li.append(st, body);
        return li;
      }));
      if (job.state === 'running') { pveEl('pveNext').disabled = true; pveEl('pveBack').disabled = true; return; }
      pve.polling = false;
      clearTimeout(pve.timer);
      pveEl('pveBack').disabled = false;
      if (job.state === 'succeeded') {
        pveEl('pveNext').hidden = true; pveEl('pveBack').hidden = true; pveEl('pveClose').textContent = 'Done';
        const session = pve.session;
        setTimeout(() => { if (pve.session === session && pveEl('pveWizard').open && !pve.polling) pveCloseWizard(); }, 4000);
      } else { pveEl('pveNext').disabled = false; pveEl('pveNext').textContent = 'Run checks again'; }
    }
    async function pveWatch() {
      clearTimeout(pve.timer);
      if (!pve.polling || !pveEl('pveWizard').open) return;
      try {
        const s = await bm.get('status');
        if (s && s.proxmox) { bm.status = s; pveShowResult(s.proxmox); }
      } catch (err) { /* try again on the next round */ }
      if (pve.polling) pve.timer = setTimeout(pveWatch, 3000);
    }
    async function pveNext() {
      pveError('');
      const next = pveEl('pveNext');
      if (pve.step === 1) {
        const conn = { endpoint: pveEl('pveEndpoint').value.trim(), username: pveEl('pveUser').value.trim() || 'root@pam',
                       password: pveEl('pvePass').value, insecure: pveEl('pveInsecure').checked };
        if (!conn.endpoint || !conn.password) { pveError('Enter the address and the root password.'); return; }
        next.disabled = true; next.textContent = 'Connecting...';
        let r;
        try { r = await bm.call('proxmox-discover', conn); } catch (err) { r = { ok: false, message: String(err) }; }
        next.disabled = false; next.textContent = 'Connect';
        if (!r.ok) { pveError(r.message || 'Could not read Proxmox VE.'); return; }
        pve.ctx = r; pve.conn = Object.assign(conn, { endpoint: r.endpoint });
        pveEl('pveInfo').textContent = `Connected to Proxmox VE ${r.version}${r.cluster ? `, cluster ${r.cluster} (${r.nodes.length} nodes)` : ''} as ${r.user}.`;
        ['pveStorage', 'pveIsoStorage', 'pveBridge'].forEach((id) => { pveEl(id).dataset.touched = ''; });
        pveEl('pveVlan').value = (r.saved || {}).vlan || '';
        pveFillNode(); pveFillIsos();
        pveGo(2);
      } else if (pve.step === 2) {
        if (!pveEl('pveNode').value || !pveEl('pveStorage').value || !pveEl('pveIsoStorage').value || !pveEl('pveBridge').value) { pveError('Pick an online node, a storage for VM disks, a storage for ISOs and a bridge.'); return; }
        const vlan = pveEl('pveVlan').value.trim();
        if (vlan && !(Number(vlan) >= 1 && Number(vlan) <= 4094)) { pveError('A VLAN tag is 1-4094, or empty for none.'); return; }
        pveFillIsos();
        pveGo(3);
      } else if (pve.step === 3) {
        const p = pveIsoChoices();
        if (!['ws2022', 'ws2025', 'win11'].some((k) => p[k].kind !== 'none')) { pveError('Pick at least one Windows version.'); return; }
        const bad = Object.values(p).find((x) => x.kind === 'volume' && !/^[A-Za-z][A-Za-z0-9._-]*:iso\/.+\.iso$/i.test(x.path));
        if (bad) { pveError('A volume id looks like local:iso/windows_11.iso.'); return; }
        pveGo(4);
      } else {
        if (pve.polling) return;
        next.disabled = true; pveEl('pveBack').disabled = true;
        const r = await runAction('Setting up Proxmox VE...', '/api/benchmarkle/proxmox-setup', {
          headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(pvePayload())
        }, (res, payload) => payload.message || 'The setup could not start.', true);
        if (!r || !r.res.ok || !r.payload.ok) { pveError((r && r.payload.message) || 'The setup could not start.'); next.disabled = false; pveEl('pveBack').disabled = false; return; }
        bm.jobs.pveSetup = r.entry;
        pve.polling = true;
        pveEl('pveChecks').hidden = true;
        pveEl('pveProgress').hidden = false; pveEl('pveProgress').textContent = 'Working: starting...';
        next.disabled = true; pveEl('pveBack').disabled = true;
        loadTesting();
        pve.timer = setTimeout(pveWatch, 3000);
      }
    }
    function pveOpen() {
      const n = (bm.status && bm.status.proxmox) || {};
      const saved = n.saved || {};
      pve.ctx = null; pve.conn = null; pve.polling = false; pve.session += 1; clearTimeout(pve.timer);
      pveEl('pveEndpoint').value = saved.endpoint || '';
      pveEl('pveUser').value = saved.username || 'root@pam';
      pveEl('pvePass').value = '';
      pveEl('pveInsecure').checked = saved.insecure !== false;
      pveEl('pveClose').textContent = 'Close';
      pveGo(1);
      pveEl('pveWizard').showModal();
      (pveEl('pveEndpoint').value ? pveEl('pvePass') : pveEl('pveEndpoint')).focus();
    }
    function pveCloseWizard() { pve.polling = false; clearTimeout(pve.timer); pveEl('pvePass').value = ''; if (pve.conn) pve.conn.password = ''; pveEl('pveWizard').close(); }
    pveEl('pveWizardBtn').addEventListener('click', pveOpen);
    pveEl('pveClose').addEventListener('click', pveCloseWizard);
    pveEl('pveWizard').addEventListener('cancel', () => { pve.polling = false; pveEl('pvePass').value = ''; });
    pveEl('pveNext').addEventListener('click', pveNext);
    pveEl('pveBack').addEventListener('click', () => { pve.polling = false; pveGo(Math.max(1, pve.step - 1)); });
    pveEl('pveNode').addEventListener('change', pveFillForNode);
    ['pveStorage', 'pveIsoStorage', 'pveBridge'].forEach((id) => pveEl(id).addEventListener('change', (e) => { e.target.dataset.touched = '1'; }));
    pveEl('pvePass').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); pveNext(); } });
    pveEl('pveIsoLink').addEventListener('click', () => pveCloseWizard());
    pveEl('pveRemoveBtn').addEventListener('click', async () => {
      const env = (bm.status && bm.status.environment.slug) || 'your environment';
      if (!confirm(`Remove the Proxmox VE settings (variables and secrets) of ${env} from GitHub? The runner, templates, VMs, tokens, monitoring and Terraform state stay as they are.`)) return;
      const r = await runAction('Removing Proxmox VE...', '/api/benchmarkle/proxmox-remove', null,
        (res, payload) => payload.message || 'The removal could not start.', true);
      if (r && r.res.ok && r.payload.ok) bm.jobs.pveRemove = r.entry;
      loadTesting();
    });

    function renderRunner(s) {
      const r = s.runner;
      if (!r) return false;
      const badge = ntxEl('runnerBadge');
      const busy = r.setup.state === 'running' || r.remove.state === 'running';
      followJob('runnerSetup', 'Self-hosted runner', r.setup, null, bm.firstLoad, true);
      followJob('runnerRemove', 'Removing the runner', r.remove, null, bm.firstLoad, true);
      const online = r.github && r.github.status === 'online';
      if (r.setup.state === 'running') setBadge(badge, 'starting...', '');
      else if (r.remove.state === 'running') setBadge(badge, 'removing...', '');
      else if (!r.registered) setBadge(badge, 'not started', '');
      else if (!r.matches_environment) setBadge(badge, `registered for ${r.environment}`, 'err');
      else setBadge(badge, online ? (r.github.busy ? 'busy' : 'online') : (r.github ? r.github.status : 'unknown'), online ? 'ok' : 'err');
      const env = s.environment.slug;
      ntxEl('runnerName').textContent = r.name || (env ? `go-euc-${env}` : 'go-euc-<environment>');
      ntxEl('runnerLabel').textContent = env ? `benchmarkle-${env}` : 'benchmarkle-<environment>';
      const info = !r.registered ? '' : `${r.name}: ${runnerState(r)}.`
        + (!r.matches_environment ? ` It belongs to environment ${r.environment}; start it again to move it to ${env}.` : '')
        + (r.state_folders ? ` ${r.state_folders} Terraform state folder${r.state_folders > 1 ? 's' : ''} in /var/lib/go-euc/tfstate (VMs may still exist).` : '');
      ntxEl('runnerInfo').textContent = info; ntxEl('runnerInfo').hidden = !info;
      const btn = ntxEl('runnerSetupBtn');
      btn.textContent = r.registered ? 'Register again' : 'Start runner';
      btn.disabled = busy || !s.github.configured || !env;
      btn.title = !env ? 'Set up your environment first' : '';
      ntxEl('runnerRemoveBtn').hidden = !r.registered && (r.container || 'none') === 'none';
      ntxEl('runnerRemoveBtn').disabled = busy;
      return busy;
    }
    ntxEl('runnerSetupBtn').addEventListener('click', async () => {
      const r = await runAction('Starting the self-hosted runner...', '/api/benchmarkle/runner-setup', null,
        (res, payload) => payload.message || 'The runner could not start.', true);
      if (r && r.res.ok && r.payload.ok) bm.jobs.runnerSetup = r.entry;
      loadTesting();
    });
    ntxEl('runnerRemoveBtn').addEventListener('click', async () => {
      if (!confirm('Stop and unregister this appliance\'s runner? Nutanix image builds and researches wait in GitHub\'s queue until a runner is back. Its Terraform state folder is kept.')) return;
      const r = await runAction('Removing the self-hosted runner...', '/api/benchmarkle/runner-remove', null,
        (res, payload) => payload.message || 'The runner could not be removed.', true);
      if (r && r.res.ok && r.payload.ok) bm.jobs.runnerRemove = r.entry;
      loadTesting();
    });

    async function loadSubscriptions(current) {
      const sel = document.getElementById('azSubscription');
      const r = await bm.get('azure-subscriptions');
      sel.textContent = '';
      (r.subscriptions || []).forEach((sub) => {
        const o = document.createElement('option'); o.value = sub.id; o.textContent = `${sub.name} (${sub.id})`;
        if (sub.id === current) o.selected = true;
        sel.append(o);
      });
    }

    async function loadAwsRegions() {
      let r;
      try { r = await bm.get('aws-regions'); } catch (err) { return; }
      const list = document.getElementById('awsRegionList');
      list.textContent = '';
      (r.regions || []).forEach((reg) => { const o = document.createElement('option'); o.value = reg.name; o.label = reg.display; list.append(o); });
    }

    async function loadResearch() {
      const sel = document.getElementById('bmResearch');
      const r = await bm.get('research');
      if (!r.ok) { sel.innerHTML = ''; const o = document.createElement('option'); o.textContent = r.message; sel.append(o); return; }
      bm.research = r.research;
      sel.textContent = '';
      r.research.forEach((f) => {
        const o = document.createElement('option'); o.value = f.config;
        o.textContent = `${CLOUD_LABEL[f.cloud] || f.cloud}: ${f.title} — ${f.scenarios} scenarios, ${f.vms} VMs`;
        sel.append(o);
      });
      showResearchInfo();
    }
    function showResearchInfo() {
      const f = bm.research.find((x) => x.config === document.getElementById('bmResearch').value);
      bmText('bmResearchInfo', f ? `${f.config} (${CLOUD_LABEL[f.cloud] || f.cloud}): ${f.description || ''}` : '');
      showReadiness();
    }
    document.getElementById('bmResearch').addEventListener('change', showResearchInfo);

    // A JSON of your own: read here only to say what it is; the appliance checks it when you press Start. It is kept
    // nowhere in the browser.
    function bmSource() { return document.querySelector('input[name=bmSource]:checked').value; }
    function readBmJson() {
      const text = document.getElementById('bmJson').value.trim();
      if (!text) return { error: '' };
      let file;
      try { file = JSON.parse(text); } catch (err) { return { error: `This isn't valid JSON: ${err.message}` }; }
      if (!file || typeof file !== 'object' || Array.isArray(file)) return { error: 'A research is a JSON object: { "research": ..., "defaults": ..., "scenarios": [...] }' };
      return { file, cloud: String((file.research || {}).cloud || 'azure') };
    }
    function showJsonInfo() {
      const j = readBmJson(), res = j.file && j.file.research || {};
      bmText('bmJsonInfo', j.file ? `${res.title || '(no title)'} (${CLOUD_LABEL[j.cloud] || j.cloud}). The appliance checks it when you press Start.` : j.error);
      showReadiness();
    }
    document.querySelectorAll('input[name=bmSource]').forEach((el) => el.addEventListener('change', () => {
      document.getElementById('bmFileBox').hidden = bmSource() !== 'file';
      document.getElementById('bmJsonBox').hidden = bmSource() !== 'json';
      showReadiness();
    }));
    document.getElementById('bmJson').addEventListener('input', showJsonInfo);
    document.getElementById('bmJsonFile').addEventListener('change', async (e) => {
      const f = e.target.files[0];
      e.target.value = '';  // picking the same file again, after a change, reads it again
      if (!f) return;
      if (f.size > 256 * 1024) { bmText('bmJsonInfo', `${f.name} is too large for a research (${Math.round(f.size / 1024)} KB).`); return; }
      document.getElementById('bmJson').value = await f.text();
      showJsonInfo();
    });

    async function loadRuns(noFollow) {
      const table = document.getElementById('bmRuns');
      const r = await bm.get('runs');
      // Runs still going (also those started elsewhere or before a reload) are followed in Activity.
      if (r.ok && !noFollow) r.runs.filter((run) => run.status !== 'completed').slice(0, 3).forEach((run) => followRun(run));
      table.textContent = '';
      if (!r.ok || !r.runs.length) { table.insertRow().insertCell().textContent = r.ok ? 'No runs yet.' : r.message; return; }
      r.runs.forEach((run) => {
        const tr = table.insertRow();
        tr.insertCell().textContent = (run.created || '').replace('T', ' ').replace('Z', '');
        const a = document.createElement('a'); a.href = run.url; a.target = '_blank'; a.rel = 'noopener';
        a.textContent = run.title; tr.insertCell().append(a);
        tr.insertCell().textContent = run.conclusion || run.status;
      });
    }
    document.getElementById('bmRunsRefresh').addEventListener('click', (e) => { e.preventDefault(); loadRuns(); loadPrs(); });

    // Research pull requests from the Research Builder, with their review state.
    async function loadPrs() {
      const box = document.getElementById('bmPrsBox');
      const table = document.getElementById('bmPrs');
      let r;
      try { r = await bm.get('research-prs'); } catch (err) { return; }
      box.hidden = !(r.ok && r.prs.length);
      if (box.hidden) return;
      const labels = { review: ['waiting for approval', ''], approved: ['approved', 'ok'], changes: ['changes requested', 'err'], merged: ['merged', 'ok'], closed: ['closed', ''] };
      table.textContent = '';
      r.prs.forEach((pr) => {
        const tr = table.insertRow();
        const state = document.createElement('span');
        const [label, kind] = labels[pr.state] || [pr.state, ''];
        setBadge(state, label, kind);
        state.title = pr.text;
        tr.insertCell().append(state);
        tr.insertCell().append(link(pr.url, `#${pr.number} ${pr.title}`));
      });
    }
    document.getElementById('bmBuilderBtn').addEventListener('click', () => {
      const w = window.open('/builder/', 'research-builder', 'width=1440,height=920');
      if (w) w.focus();
      // When the builder closes, show the new pull request here.
      const timer = setInterval(() => { if (!w || w.closed) { clearInterval(timer); loadPrs(); } }, 2000);
    });

    document.getElementById('claudeForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const input = e.target.elements.token;
      await runAction('Checking the Claude token with Claude Code (up to a minute)...', '/api/claude-token', {
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token: input.value.trim() })
      }, (res, p) => p.message || (res.ok ? 'Saved.' : 'Error.'));
      input.value = ''; loadTesting();
    });
    document.getElementById('claudeClearBtn').addEventListener('click', async () => {
      if (!confirm('Remove the Claude token from the appliance? Ask Claude is then unavailable until a token is saved again.')) return;
      await runAction('Removing the Claude token...', '/api/claude-token', {
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token: '' })
      }, (res, p) => p.message || 'Done.');
      loadTesting();
    });
    // Setup > Claude > Connect your own Claude Code (go-euc-mcp.py): access tokens for the appliance's MCP server.
    async function loadMcpTokens() {
      const list = document.getElementById('mcpTokens');
      try {
        const r = await fetch('/api/mcp-tokens', { cache: 'no-store' });
        const p = await r.json();
        list.replaceChildren(...(p.tokens || []).map((tk) => {
          const li = document.createElement('li');
          li.textContent = `${tk.name} (...${tk.hint}), made ${tk.created.slice(0, 10)}${tk.by ? ' by ' + tk.by : ''}, ${tk.used ? 'last used ' + tk.used.slice(0, 16).replace('T', ' ') : 'not used yet'} `;
          const b = document.createElement('button');
          b.type = 'button'; b.textContent = 'Revoke';
          b.addEventListener('click', async () => {
            if (!confirm(`Revoke the token “${tk.name}”? Claude Code using it loses access to the appliance.`)) return;
            await runAction('Revoking the token...', '/api/mcp-tokens/revoke', {
              headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: tk.id })
            }, (res, q) => q.message || 'Done.');
            loadMcpTokens();
          });
          li.append(b);
          return li;
        }));
      } catch (err) { list.replaceChildren(); }
    }
    document.getElementById('mcpForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const name = e.target.elements.name.value.trim() || 'Claude Code';
      const r = await fetch('/api/mcp-tokens', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name }) });
      const p = await r.json().catch(() => ({}));
      if (!r.ok || !p.token) { alert(p.message || 'Could not make a token.'); return; }
      document.getElementById('mcpCommand').textContent =
        `claude mcp add --transport http go-euc-appliance ${location.origin}/mcp --header "Authorization: Bearer ${p.token}"`;
      document.getElementById('mcpNew').hidden = false;
      e.target.elements.name.value = '';
      loadMcpTokens();
    });
    document.getElementById('githubForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const input = e.target.elements.token;
      await bm.post('github-token', { token: input.value.trim() }, 'Checking the GitHub token...', 'Saved.');
      input.value = ''; bm.research = []; loadTesting();
    });
    document.getElementById('githubClearBtn').addEventListener('click', async () => {
      if (!confirm('Remove the GitHub token from the appliance?')) return;
      await bm.post('github-token/clear', {}, 'Removing the GitHub token...', 'Removed.');
      loadTesting();
    });
    document.getElementById('envForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      await bm.post('environment', { name: e.target.elements.name.value, obux_email: e.target.elements.obux_email.value },
        'Setting up your environment (InfluxDB token, GitHub environment, secrets and variables)...', 'Environment ready.');
      loadTesting();
    });
    document.getElementById('azLoginBtn').addEventListener('click', async () => {
      const r = await bm.post('azure-login', { tenant: document.getElementById('azTenant').value.trim() }, 'Azure sign-in...', 'Started.', true);
      if (r && r.payload.ok !== false) { if (bm.jobs.azLogin && bm.jobs.azLogin.running) bm.jobs.azLogin.finish(false, 'Replaced by a new sign-in.'); bm.jobs.azLogin = r.entry; }
      document.getElementById('azSubscription').textContent = '';
      setTimeout(loadTesting, 2000);
    });
    // Sign out of a cloud: the sign-in is only needed for Setup.ps1 and the Research Builder's check (docs/security.md)
    for (const [btn, cloud, name] of [['azSignOutBtn', 'azure', 'Azure'], ['awsSignOutBtn', 'aws', 'AWS'], ['gcpSignOutBtn', 'gcp', 'Google Cloud']]) {
      document.getElementById(btn).addEventListener('click', async () => {
        if (!confirm(`Sign the appliance out of ${name}? Research keeps running: GitHub signs in to ${name} itself. Sign in again to run Setup.ps1 or the Research Builder's ${name} check.`)) return;
        await bm.post('cloud-signout', { cloud }, `Signing out of ${name}...`, 'Signed out.');
        loadTesting();
      });
    }
    document.getElementById('azCancelBtn').addEventListener('click', async () => {
      await bm.post('azure-cancel', {}, 'Stopping the Azure sign-in or setup...', 'Stopped.'); loadTesting();
    });
    document.getElementById('azSetupBtn').addEventListener('click', async () => {
      const sub = document.getElementById('azSubscription');
      if (!sub.value) return;
      if (!confirm(`Run scripts/azure/Setup.ps1 in ${sub.options[sub.selectedIndex].text}? It creates a resource group with Terraform state storage, a managed identity with Contributor on the subscription, and sets your environment's Azure variables.`)) return;
      const r = await bm.post('azure-setup', { subscription: sub.value, location: document.getElementById('azLocation').value.trim() },
        'Azure Setup.ps1...', 'Started.', true);
      if (r && r.payload.ok !== false) bm.jobs.azSetup = r.entry;
      setTimeout(loadTesting, 2000);
    });
    document.getElementById('awsLoginBtn').addEventListener('click', async () => {
      const r = await bm.post('aws-login', { region: document.getElementById('awsRegion').value.trim() }, 'AWS sign-in...', 'Started.', true);
      if (r && r.payload.ok !== false) { if (bm.jobs.awsLogin && bm.jobs.awsLogin.running) bm.jobs.awsLogin.finish(false, 'Replaced by a new sign-in.'); bm.jobs.awsLogin = r.entry; }
      setTimeout(loadTesting, 2000);
    });
    document.getElementById('awsCodeForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const input = e.target.elements.code;
      if (!input.value.trim()) return;
      await bm.post('aws-login-code', { code: input.value.trim() }, 'Sending the AWS authorization code...', 'Code sent.');
      input.value = '';
      setTimeout(loadTesting, 2000);
    });
    document.getElementById('awsCancelBtn').addEventListener('click', async () => {
      await bm.post('aws-cancel', {}, 'Stopping the AWS sign-in or setup...', 'Stopped.'); loadTesting();
    });
    document.getElementById('awsSetupBtn').addEventListener('click', async () => {
      const acct = (bm.status && bm.status.aws.account) || {};
      const region = document.getElementById('awsSetupRegion').value.trim();
      if (!confirm(`Run scripts/aws/Setup.ps1 in AWS account ${acct.account_id || '?'} (${region})? It creates (or reuses) an S3 bucket for the Terraform state, GitHub's OIDC identity provider and an IAM role for your environment, and sets your environment's AWS variables.`)) return;
      const r = await bm.post('aws-setup', { region, research_regions: document.getElementById('awsResearchRegions').value.trim() },
        'AWS Setup.ps1...', 'Started.', true);
      if (r && r.payload.ok !== false) bm.jobs.awsSetup = r.entry;
      setTimeout(loadTesting, 2000);
    });
    document.getElementById('gcpLoginBtn').addEventListener('click', async () => {
      const r = await bm.post('gcp-login', {}, 'Google Cloud sign-in...', 'Started.', true);
      if (r && r.payload.ok !== false) { if (bm.jobs.gcpLogin && bm.jobs.gcpLogin.running) bm.jobs.gcpLogin.finish(false, 'Replaced by a new sign-in.'); bm.jobs.gcpLogin = r.entry; }
      setTimeout(loadTesting, 2000);
    });
    document.getElementById('gcpCodeForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const input = e.target.elements.code;
      if (!input.value.trim()) return;
      await bm.post('gcp-login-code', { code: input.value.trim() }, 'Sending the Google verification code...', 'Code sent.');
      input.value = '';
      setTimeout(loadTesting, 2000);
    });
    document.getElementById('gcpCancelBtn').addEventListener('click', async () => {
      await bm.post('gcp-cancel', {}, 'Stopping the Google Cloud sign-in or setup...', 'Stopped.'); loadTesting();
    });
    document.getElementById('gcpSetupBtn').addEventListener('click', async () => {
      const g = (bm.status && bm.status.gcp) || {};
      const project = document.getElementById('gcpProject').value.trim();
      const region = document.getElementById('gcpRegion').value.trim();
      if (!confirm(`Run scripts/gcp/Setup.ps1 as ${(g.account || {}).account || '?'}${project ? ` in project ${project}` : ''} (${region})? It creates (or reuses) the research project (and links billing to a new one), a state bucket, a workload identity pool and a service account for your environment, and sets your environment's GCP variables.`)) return;
      const r = await bm.post('gcp-setup', { region, project_id: project, billing_account: document.getElementById('gcpBilling').value.trim() },
        'Google Cloud Setup.ps1...', 'Started.', true);
      if (r && r.payload.ok !== false) bm.jobs.gcpSetup = r.entry;
      setTimeout(loadTesting, 2000);
    });
    async function startResearch() {
      const json = bmSource() === 'json';
      const validateOnly = document.getElementById('bmValidateOnly').checked;
      let f, what;  // f: title, cloud, scenarios and VMs; what: the research as the appliance takes it
      if (json) {
        const j = readBmJson();
        if (!j.file) { bmText('bmJsonInfo', j.error || 'Paste a research JSON, or pick a file.'); return; }
        if (bm.status && (bm.status.workflow || {}).config_json === false) { alert(noJsonText()); return; }
        bmText('bmJsonInfo', 'Checking the research...');
        let c;
        try { c = await bm.call('check-research', { file: j.file }); } catch (err) { c = { message: 'The appliance didn\'t answer.' }; }
        if (!c.ok) { bmText('bmJsonInfo', c.message || 'The check failed.'); return; }
        if (!c.passes) { bmText('bmJsonInfo', 'Not ready to run:\n' + c.problems.map((p) => `• ${p}`).join('\n')); return; }
        f = c.summary; what = { file: j.file };
        bmText('bmJsonInfo', `${f.title} (${CLOUD_LABEL[f.cloud] || f.cloud}): ${f.scenarios} scenarios, ${f.vms} VMs. It passes the checks.`);
      } else {
        const config = document.getElementById('bmResearch').value;
        if (!config) return;
        f = bm.research.find((x) => x.config === config) || {}; what = { config };
      }
      const cloud = f.cloud || 'azure', title = f.title || what.config;
      if (validateOnly ? everyJobOnRunner() && runnerProblem() : bm.status && !readiness(cloud)[1]) {
        alert((validateOnly ? runnerProblem() : readiness(cloud)[0]) || 'Your environment is not ready for a real run yet.'); return;
      }
      const vms = { azure: 'Azure VMs', aws: 'AWS EC2 instances', gcp: 'Google Cloud VMs' }[cloud] || 'VMs';
      const where = { azure: 'in your subscription', aws: 'in your account', gcp: 'in your project' }[cloud] || `on your own ${CLOUD_NAME[cloud] || cloud}`;
      if (!validateOnly && !confirm(`Start "${title}" (${CLOUD_LABEL[cloud] || cloud}) for real? It deploys ${f.vms || 'several'} real ${vms} across ${f.scenarios || '?'} scenarios ${where}, which can cost money.`
        + (json ? '\n\nNo maintainer has reviewed this research: a direct run skips the review that a pull request gives.' : ''))) return;
      const r = await bm.post('run', { ...what, validate_only: validateOnly, analyse: document.getElementById('bmAnalyse').checked },
        `${validateOnly ? 'Validate' : 'Research'}: ${title}...`, 'Started.', true);
      if (r && r.payload.ok !== false) {
        if (r.payload.run) followRun(r.payload.run, r.entry);
        else r.entry.finish(true, r.payload.message || 'Requested.');
      }
      loadRuns();
    }
    document.getElementById('bmRunBtn').addEventListener('click', async (e) => {
      e.target.disabled = true;  // checking a JSON takes a moment: no second start meanwhile
      try { await startResearch(); } finally { e.target.disabled = false; }
    });
    loadTesting();

    // Collapsible sections and Setup steps (state per id in localStorage, expanded by default).
    // On-Prem Providers > Installation ISOs: Windows and Nutanix VirtIO ISOs (go-euc-iso.py), served to Prism Central on port 8090.
    const iso = { status: null, timer: null, entries: {}, uploads: {}, autoChecked: false };
    const fmtSize = (n) => (n === null || n === undefined) ? '?' : `${(n / 1e9).toFixed(1)} GB`;
    async function isoCall(path, body) {
      const r = await fetch('/api/iso/' + path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
      return r.json();
    }
    function isoPct(j) { return j && j.total ? Math.min(100, Math.floor(100 * (j.done || 0) / j.total)) : null; }
    function isoJobText(i) {
      const j = i.job, p = isoPct(j);
      if (j.phase === 'checking') return 'Checking the file...';
      if (j.phase === 'hashing') return `Computing SHA-256: ${p === null ? '' : p + '%'}`;
      const verb = j.phase === 'uploading' ? (iso.uploads[i.slot] ? 'Uploading' : 'Upload paused') : 'Downloading';
      return `${verb}: ${p === null ? fmtSize(j.done) : `${p}% (${fmtSize(j.done)} of ${fmtSize(j.total)})`}`;
    }
    // A background download or check gets one Activity entry per ISO while it runs.
    function isoFollow(i) {
      const j = i.job;
      let e = iso.entries[i.slot];
      if (j.state === 'running' && (!e || !e.running)) e = iso.entries[i.slot] = act.add(`${i.label} ISO`, true);
      if (!e || !e.running) return;
      if (j.state === 'running') {
        e.status(isoJobText(i)).output(j.log || '');
        const p = isoPct(j);
        if (p !== null) e.progress(p / 100);
      } else if (j.state === 'succeeded' || j.state === 'failed') {
        e.output(j.log || '');
        e.finish(j.state === 'succeeded', j.state === 'succeeded' ? `${i.label}: published as ${i.file}.`
          : `${i.label}: ${lastLine(j.log).replace(/^\[iso\] (ERROR: )?/, '') || 'failed.'}`);
      } else if (j.state === 'none' && !iso.uploads[i.slot]) {
        e.finish(false, `${i.label}: stopped.`);
      }
    }
    function isoBtn(text, onClick, cls, title) {
      const b = document.createElement('button');
      b.type = 'button'; b.className = 'small' + (cls ? ' ' + cls : ''); b.textContent = text;
      if (title) b.title = title;
      b.addEventListener('click', onClick);
      return b;
    }
    function isoHint(text, warn) { const p = document.createElement('p'); p.className = 'hint' + (warn ? ' warn' : ''); p.textContent = text; return p; }
    const ISO_SOURCE = { microsoft: 'from Microsoft', nutanix: 'from Nutanix', url: 'from a link', upload: 'uploaded' };
    function renderIso(s) {
      iso.status = s;
      // Keep an open link box (and what's typed in it) when the list is redrawn during a download.
      const typed = {};
      const helpOpen = {};
      document.querySelectorAll('#isoList .iso').forEach((r) => {
        const help = r.querySelector('details');
        if (help) helpOpen[r.dataset.slot] = help.open;
        const box = r.querySelector('.iso__link');
        if (box && !box.hidden) typed[r.dataset.slot] = { value: box.querySelector('input').value, focus: box.contains(document.activeElement) };
      });
      const rows = s.isos.map((i) => {
        const row = document.createElement('div');
        row.className = 'iso';
        row.dataset.slot = i.slot;
        const busy = i.job.state === 'running' || i.job.state === 'uploading';
        const upd = i.present && i.update && i.update.available;
        const head = document.createElement('div'); head.className = 'iso__head';
        const name = document.createElement('strong'); name.textContent = i.label;
        const badge = document.createElement('span'); badge.className = 'badge';
        setBadge(badge, busy ? isoJobText(i).split(':')[0].toLowerCase() : upd ? 'update available' : i.present ? 'ready' : 'not added', i.present && !busy && !upd ? 'ok' : '');
        head.append(name, badge);
        row.append(head);
        if (i.present) {
          const when = (i.updated || '').slice(0, 10);
          row.append(isoHint(`${i.file} · ${fmtSize(i.size)} · ${i.release || i.original_name || ''} · ${ISO_SOURCE[i.source] || ''}${when ? ' on ' + when : ''}`));
          const urlRow = document.createElement('div'); urlRow.className = 'iso__url';
          const code = document.createElement('code'); code.textContent = i.url; code.title = `SHA-256 ${i.sha256}`;
          urlRow.append(code, isoBtn('Copy URL', async (ev) => {
            try { await navigator.clipboard.writeText(i.url); ev.target.textContent = 'Copied'; } catch (err) { ev.target.textContent = 'Select and copy'; }
            setTimeout(() => { ev.target.textContent = 'Copy URL'; }, 2000);
          }));
          row.append(urlRow);
          const sha = isoHint(`SHA-256 ${i.sha256}`); sha.classList.add('iso__sha');
          row.append(sha);
          if (upd) row.append(isoHint(`Update available: ${i.update.detail}${i.update.size ? ` (${fmtSize(i.update.size)})` : ''}. The current file stays in use until the new one is downloaded and checked.`, true));
          else if (i.updates && i.update && i.update.error) row.append(isoHint(`Couldn't check for updates: ${i.update.error}`, true));
        } else if (!busy) {
          row.append(isoHint(i.evaluation ? `Not added yet. ${i.download_label} fetches ${i.evaluation.release} from ${i.vendor_name}.` : 'Not added yet.'));
        }
        if (busy) {
          const bar = document.createElement('progress'); bar.max = 100;
          const p = isoPct(i.job);
          if (p !== null) bar.value = p;
          row.append(bar, isoHint(isoJobText(i) + (i.job.state === 'uploading' && !iso.uploads[i.slot] ? '. Choose the same file with Upload to resume.' : '')));
        }
        const actions = document.createElement('div'); actions.className = 'iso__actions';
        const linkBox = document.createElement('div'); linkBox.className = 'iso__link'; linkBox.hidden = true;
        const linkInput = document.createElement('input'); linkInput.type = 'text'; linkInput.placeholder = 'https://.../file.iso';
        linkBox.append(linkInput, isoBtn('Download', () => isoDownload(i, linkInput.value.trim()), 'primary'));
        const file = document.createElement('input'); file.type = 'file'; file.accept = '.iso'; file.hidden = true;
        file.addEventListener('change', () => { if (file.files[0]) isoUpload(i, file.files[0]); });
        if (busy && !(i.job.state === 'uploading' && !iso.uploads[i.slot])) {
          actions.append(isoBtn('Cancel', () => isoCancel(i)));
        } else {
          if (upd) actions.append(isoBtn('Update', () => isoDownload(i, i.source === 'url' ? i.source_url : ''), 'primary'));
          if (i.evaluation && !(i.present && i.source === i.vendor)) {
            actions.append(isoBtn(i.download_label, () => isoDownload(i, ''), upd || i.present ? '' : 'primary', `${i.evaluation.release}, from ${i.vendor_name}`));
          }
          actions.append(isoBtn('Paste a link', () => { linkBox.hidden = !linkBox.hidden; if (!linkBox.hidden) linkInput.focus(); }));
          actions.append(isoBtn(i.job.state === 'uploading' ? 'Resume upload' : 'Upload', () => file.click()));
          if (i.job.state === 'uploading') actions.append(isoBtn('Cancel upload', () => isoCancel(i)));
          if (i.present) actions.append(isoBtn('Delete', () => isoDelete(i)));
        }
        row.append(actions, linkBox, file);
        // Step-by-step help (the Nutanix VirtIO ISO): a small fold-out under the buttons
        if (i.help) {
          const help = document.createElement('details'); help.className = 'billing-help';
          const sum = document.createElement('summary'); sum.textContent = i.help.summary;
          const ol = document.createElement('ol'); ol.className = 'hint';
          i.help.steps.forEach((text, n) => {
            const li = document.createElement('li'); li.textContent = text;
            if (n === 0 && i.help.link) li.append(' ', link(i.help.link, i.help.link_text || i.help.link));
            ol.append(li);
          });
          help.append(sum, ol);
          help.open = Boolean(helpOpen[i.slot]);
          row.append(help);
        }
        if (typed[i.slot]) {
          linkBox.hidden = false; linkInput.value = typed[i.slot].value;
          if (typed[i.slot].focus) setTimeout(() => linkInput.focus(), 0);
        }
        isoFollow(i);
        return row;
      });
      document.getElementById('isoList').replaceChildren(...rows);
      const ready = s.isos.filter((i) => i.present).length;
      const updates = s.isos.filter((i) => i.present && i.update && i.update.available);
      setBadge(document.getElementById('isoBadge'), updates.length ? `${updates.length} update${updates.length > 1 ? 's' : ''}` : `${ready} of ${s.isos.length} added`, ready && !updates.length ? 'ok' : '');
      const base = document.getElementById('isoBase');
      base.href = s.server.base_url + '/'; base.textContent = s.server.base_url + '/';
      needsHint('isoServerWarn', s.server.running ? '' : 'The ISO server (go-euc-iso-server) is not running, so Prism Central cannot download the ISOs: run Maintenance > Run Full Appliance Update, or restart the appliance.');
      document.getElementById('isoInfo').textContent = `Free disk: ${fmtSize(s.disk.free)} of ${fmtSize(s.disk.total)} (each Windows ISO needs 5 to 8 GB). `
        + (s.updates_checked ? `Updates checked ${new Date(s.updates_checked).toLocaleString()}.` : '');
      const upAll = document.getElementById('isoUpdateAllBtn');
      upAll.hidden = updates.length < 2;
      upAll.onclick = () => updates.forEach((i) => isoDownload(i, i.source === 'url' ? i.source_url : ''));
    }
    async function loadIso() {
      clearTimeout(iso.timer);
      let s;
      try { s = await (await fetch('/api/iso/status', { cache: 'no-store' })).json(); } catch (err) { s = null; }
      if (!s || !s.ok) { setBadge(document.getElementById('isoBadge'), 'unavailable', 'err'); return; }
      renderIso(s);
      if (s.isos.some((i) => i.job.state === 'running')) iso.timer = setTimeout(loadIso, 3000);
      // Once a day, ask the sources of the downloaded ISOs whether a newer file exists (HEAD requests only).
      const stale = !s.updates_checked || Date.now() - new Date(s.updates_checked).getTime() > 86400000;
      if (!iso.autoChecked && stale && s.isos.some((i) => i.present && i.updates && i.source !== 'upload')) {
        iso.autoChecked = true;
        isoCall('check-updates').then((r) => { if (r.ok) renderIso(r); }).catch(() => {});
      }
    }
    async function isoDownload(i, url) {
      if (i.present && !confirm(`Replace ${i.file} with ${url ? 'the file at that link' : `the latest from ${i.vendor_name}`}? The current file stays in use until the new one is downloaded and checked.`)) return;
      const r = await runAction(`Downloading the ${i.label} ISO...`, '/api/iso/download', {
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ slot: i.slot, url })
      }, (res, payload) => payload.message || 'Download returned an error.', true);
      if (r && r.res.ok) iso.entries[i.slot] = r.entry;
      loadIso();
    }
    async function isoCancel(i) {
      if (iso.uploads[i.slot]) { iso.uploads[i.slot].cancel = true; return; }
      await runAction(`Cancelling the ${i.label} ISO...`, '/api/iso/cancel', {
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ slot: i.slot })
      }, (res, payload) => payload.message || 'Cancel returned an error.');
      loadIso();
    }
    async function isoDelete(i) {
      if (!confirm(`Delete ${i.file}? Image builds that still point at its URL will fail until you add it again.`)) return;
      await runAction(`Deleting the ${i.label} ISO...`, '/api/iso/delete', {
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ slot: i.slot })
      }, (res, payload) => payload.message || 'Delete returned an error.');
      loadIso();
    }
    // Upload in chunks; every chunk says where it starts, so a dropped connection resumes where the file ends.
    async function isoUpload(i, file) {
      if (i.present && !confirm(`Replace ${i.file} with ${file.name}? The current file stays in use until the upload is checked.`)) return;
      const entry = act.add(`Uploading ${file.name} as ${i.file}`);
      const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
      let start;
      try { start = await isoCall('upload-start', { slot: i.slot, name: file.name, size: file.size }); } catch (err) { start = { ok: false, message: String(err) }; }
      if (!start.ok) { entry.finish(false, start.message || 'The upload could not start.'); return; }
      const up = iso.uploads[i.slot] = { cancel: false };
      let offset = start.offset;
      const t0 = Date.now(), from = offset;
      loadIso();
      try {
        while (offset < file.size) {
          if (up.cancel) {
            await isoCall('cancel', { slot: i.slot });
            entry.finish(false, 'Upload cancelled; the partial file is removed.');
            return;
          }
          let body = null;
          for (let attempt = 0; ; attempt++) {
            try {
              const res = await fetch(`/api/iso/upload?slot=${encodeURIComponent(i.slot)}&offset=${offset}`, {
                method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: file.slice(offset, Math.min(offset + start.chunk, file.size))
              });
              body = await res.json();
            } catch (err) { body = null; }
            if (body && (body.ok || typeof body.offset === 'number')) break;
            if (body && body.message && !body.ok) throw new Error(body.message);
            if (attempt >= 5) throw new Error('the connection keeps failing');
            entry.status(`Connection lost, retrying in ${3 * (attempt + 1)}s...`);
            await sleep(3000 * (attempt + 1));
          }
          offset = body.offset;
          const rate = (offset - from) / Math.max(1, (Date.now() - t0) / 1000);
          entry.status(`${Math.floor(100 * offset / file.size)}% (${fmtSize(offset)} of ${fmtSize(file.size)}) at ${(rate / 1e6).toFixed(0)} MB/s`);
          entry.progress(offset / file.size);
        }
      } catch (err) {
        entry.finish(false, `Upload stopped: ${err.message || err}. Choose the same file again to resume.`);
        return;
      } finally {
        delete iso.uploads[i.slot];
        loadIso();
      }
      const done = await isoCall('upload-finish', { slot: i.slot });
      if (!done.ok) { entry.finish(false, done.message || 'The upload could not be checked.'); return; }
      entry.status(done.message);
      iso.entries[i.slot] = entry;
      loadIso();
    }
    document.getElementById('isoCheckBtn').addEventListener('click', async () => {
      const r = await runAction('Checking the ISOs for updates...', '/api/iso/check-updates', null,
        (res, payload) => payload.message || 'The check returned an error.');
      if (r && r.payload && r.payload.ok) renderIso(r.payload); else loadIso();
    });
    loadIso();

    function makeFoldable(box, head) {
      if (!box || !head) return;
      const key = 'goeuc.fold.' + box.id;
      head.classList.add('fold'); head.setAttribute('role', 'button'); head.tabIndex = 0;
      const btn = document.createElement('span'); btn.className = 'fold-btn'; btn.setAttribute('aria-hidden', 'true');
      btn.innerHTML = '<svg viewBox="0 0 24 24"><path d="M6 9l6 6 6-6" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/></svg>';
      if (head.tagName === 'H2') head.prepend(btn); else head.append(btn);
      const set = (collapsed, save) => {
        box.classList.toggle('collapsed', collapsed);
        head.setAttribute('aria-expanded', String(!collapsed));
        if (save) { try { if (collapsed) localStorage.setItem(key, '1'); else localStorage.removeItem(key); } catch (err) { /* private mode */ } }
      };
      const toggle = () => set(!box.classList.contains('collapsed'), true);
      head.addEventListener('click', (e) => { if (!e.target.closest('a, button, input, select')) toggle(); });
      head.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(); } });
      let saved = null;
      try { saved = localStorage.getItem(key); } catch (err) { saved = null; }
      set(saved === '1', false);
      box.expand = () => { if (box.classList.contains('collapsed')) set(false, true); };
    }
    document.querySelectorAll('.content > section[id]').forEach((s) => makeFoldable(s, s.querySelector(':scope > h2')));
    document.querySelectorAll('.card.step[id]').forEach((c) => makeFoldable(c, c.querySelector(':scope > h3')));
    // Jumping to a section or step (nav, links, #hash) expands it.
    function reveal(id) {
      const el = id ? document.getElementById(id) : null;
      if (!el) return;
      const sec = el.closest('section');
      if (sec && sec.expand) sec.expand();
      if (el.expand) el.expand();
    }
    document.addEventListener('click', (e) => {
      const a = e.target.closest('a[href^="#"]');
      if (a && a.getAttribute('href').length > 1) reveal(decodeURIComponent(a.getAttribute('href').slice(1)));
    });
    window.addEventListener('hashchange', () => reveal(decodeURIComponent(location.hash.slice(1))));
    if (location.hash) reveal(decodeURIComponent(location.hash.slice(1)));

    // Web ports (nginx): standard 80/443 or alternative 8080/4443.
    async function loadPorts() {
      const badge = document.getElementById('portsBadge');
      try {
        const res = await fetch('/api/ports', { cache: 'no-store' });
        const p = await res.json();
        setBadge(badge, `HTTP ${p.http} / HTTPS ${p.https}`, 'ok');
        document.querySelectorAll('input[name=portProfile]').forEach((r) => { r.checked = (r.value === p.profile); });
      } catch (err) {
        setBadge(badge, 'unknown', 'err');
      }
    }
    loadPorts();

    document.getElementById('portsBtn').addEventListener('click', async () => {
      const choice = document.querySelector('input[name=portProfile]:checked');
      if (!choice) return;
      const ports = choice.value === 'alternative' ? 'HTTP 8080 and HTTPS 4443' : 'HTTP 80 and HTTPS 443';
      if (!confirm(`Switch the web server to ${ports}? The page reloads on the new address; update your router's port forwards to match.`)) return;
      const result = await runAction('Changing web ports...', '/api/ports', {
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ profile: choice.value })
      }, (res, payload) => payload.message || (res.ok ? 'Ports changed.' : 'Changing ports returned an error.'));
      if (!result || !result.res.ok || !result.payload.changed) return;
      const target = `https://${location.hostname}${result.payload.https === 443 ? '' : ':' + result.payload.https}/`;
      result.entry.status(`${result.payload.message} Moving to ${target} ...`);
      setBusyState(true);
      // Wait for the restart, then follow the page to its new address.
      setTimeout(() => { location.href = target; }, 10000);
    });

    document.querySelectorAll('.collector').forEach((card) => {
      const type = card.dataset.collector;
      const label = card.dataset.label || card.querySelector('h3, h4').firstChild.textContent.trim();
      const form = card.querySelector('form');

      form.addEventListener('submit', async (event) => {
        event.preventDefault();
        const result = await runAction(`Saving ${label} settings and starting the collector (about a minute)...`,
          `/api/collectors/${type}/configure`, {
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              address: form.elements.address.value.trim(),
              username: form.elements.username.value.trim(),
              password: form.elements.password.value,
              verify_tls: form.elements.verify_tls.checked
            })
          }, (res, payload) => payload.message || (res.ok ? `${label} collector started.` : `${label} collector returned an error.`));
        if (result && result.res.ok) form.elements.password.value = '';
        loadCollector(card);
      });

      card.querySelector('[data-role=stop]').addEventListener('click', async () => {
        await runAction(`Stopping the ${label} collector...`, `/api/collectors/${type}/disable`, null,
          (res, payload) => payload.message || (res.ok ? `${label} collector stopped.` : `Failed to stop the ${label} collector.`));
        loadCollector(card);
      });

      loadCollector(card);
    });
  </script>
  <footer>
    <div class="footer__inner">
      <span>GO-EUC Appliance</span>
      <span><a href="https://www.go-euc.com/" target="_blank" rel="noopener">go-euc.com</a> &middot; <a href="https://github.com/GO-EUC/Influx_grafana_deploy" target="_blank" rel="noopener">GitHub</a></span>
    </div>
  </footer>
</body>
</html>
EOF
  chmod 644 "${PUBLIC_INDEX_FILE}"
  "${NGINX_CERT_SETUP_SCRIPT}" || true
  # Web server ports (config.env APPLIANCE_HTTP_PORT / APPLIANCE_HTTPS_PORT; default 80/443):
  # writes the redirect now; the installer publishes nginx on the same ports.
  /usr/local/bin/go-euc-set-ports.sh "${APPLIANCE_HTTP_PORT:-80}" "${APPLIANCE_HTTPS_PORT:-443}" --no-restart || true

  systemctl daemon-reload || true
  systemctl enable --now go-euc-webfiles.service || true
}

publish_telegraf_files() {
  local install_md_source="${TELEGRAF_SOURCE_DIR}/WINDOWS_INSTALL.md"
  local install_md_dest="${TELEGRAF_PUBLIC_DIR}/WINDOWS_INSTALL.md"
  local install_html_dest="${TELEGRAF_PUBLIC_DIR}/WINDOWS_INSTALL.html"

  mkdir -p "${TELEGRAF_PUBLIC_DIR}"

  if [[ -f "${install_md_source}" ]]; then
    cp -f "${install_md_source}" "${install_md_dest}"
    chmod 644 "${install_md_dest}" || true

    cat > "${install_html_dest}" <<'EOF'
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Telegraf Windows Install</title>
  <style>
    body { font-family: Arial, sans-serif; margin: 2rem; line-height: 1.6; max-width: 1000px; }
    .links a { display: inline-block; margin-right: 1rem; }
    pre { background: #f6f8fa; padding: 1rem; border: 1px solid #d0d7de; border-radius: 6px; overflow: auto; }
    code { background: #f6f8fa; padding: 0.1rem 0.25rem; border-radius: 4px; }
    h1, h2, h3 { margin-top: 1.5rem; }
  </style>
</head>
<body>
  <h1>Telegraf Windows Install</h1>
  <p class="links">
    <a href="/telegraf/">Back to /telegraf/</a>
    <a href="/telegraf/WINDOWS_INSTALL.md">Raw markdown</a>
  </p>
  <div id="content">Loading documentation...</div>
  <script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>
  <script>
    (async () => {
      const content = document.getElementById('content');
      try {
        const res = await fetch('/telegraf/WINDOWS_INSTALL.md', { cache: 'no-store' });
        const md = await res.text();
        if (window.marked && typeof window.marked.parse === 'function') {
          content.innerHTML = window.marked.parse(md);
        } else {
          content.innerHTML = '<pre></pre>';
          content.querySelector('pre').textContent = md;
        }
      } catch (err) {
        content.innerHTML = '<pre></pre>';
        content.querySelector('pre').textContent = String(err);
      }
    })();
  </script>
</body>
</html>
EOF
    chmod 644 "${install_html_dest}" || true
  fi

  # Render telegraf.conf / telegraf_vsphere.conf with org, URL, write-only token and TLS mode.
  "${TELEGRAF_PUBLISH_SCRIPT}" || true

  "${TELEGRAF_REFRESH_SCRIPT}" || true
}

configure_upgrade_timer
configure_web_file_host

# In appliance mode first boot uses the baked-in dashboard bundle.
INSTALLER_DASHBOARDS_ZIP_URL=""
if [[ -f "${LOCAL_DASHBOARD_ZIP}" ]]; then
  INSTALLER_DASHBOARDS_ZIP_URL="file://${LOCAL_DASHBOARD_ZIP}"
fi

if [[ ! -x "${INSTALLER}" ]]; then
  chmod +x "${INSTALLER}"
fi

# Service overrides from config.env (see config.env.example) are plain shell variables here;
# export the ones that are set so the installer (a separate process) actually receives them.
for override in PORTAINER_ADMIN_USER PORTAINER_ADMIN_PASSWORD INFLUX_ADMIN_USER INFLUX_ADMIN_PASSWORD \
  INFLUX_ADMIN_ORG INFLUX_INIT_BUCKET GRAFANA_ADMIN_USER GRAFANA_ADMIN_PASSWORD; do
  if [[ -n "${!override:-}" ]]; then
    export "${override?}"
  fi
done

# The install log contains generated credentials: keep it root-only.
install -m 600 /dev/null "${LOG_FILE}"
DASHBOARDS_ZIP_URL="${INSTALLER_DASHBOARDS_ZIP_URL}" "${INSTALLER}" | tee "${LOG_FILE}"
add_login_user_to_docker_group
"${LE_RENEW_SCRIPT}" auto || true
publish_final_summary
/usr/local/bin/go-euc-s3.py publish || true

# The address everything was set up with: go-euc-address-changed.sh refreshes it all when DHCP gives a new one.
/usr/local/bin/go-euc-address-changed.sh --record || true
date -u +"%Y-%m-%dT%H:%M:%SZ" > "${MARKER_FILE}"
