#!/usr/bin/env bash
# Change the appliance's IP address after setup: a static address (e.g. to take over an old
# appliance's address once it has been shut down), or back to DHCP.
#
#   sudo go-euc-change-ip <ip/prefix> [gateway] [dns-servers-comma-separated]
#   sudo go-euc-change-ip dhcp
#   sudo go-euc-change-ip --try <seconds> <ip/prefix | dhcp> ...
#
# --try (the landing page's Setup > Network uses it): keeps the old settings, and puts them back unless the change
# is confirmed in time (/run/go-euc/network-confirmed, written by POST /api/network/confirm from the appliance's
# new address), so a wrong address can't lock you out. /run/go-euc/network-pending.json says what is waiting.
#
# Gateway and DNS default to the current ones. Updates /etc/go-euc/config.env and the netplan
# configuration, applies it, then refreshes everything that depends on the address
# (go-euc-address-changed.sh: the config.txt local-subnet list, the Telegraf downloads and the
# console banner). Run it from the VM console: an SSH session to the old address is cut off
# when the address changes.

set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  exec sudo "$0" "$@"
fi

TRY_SECONDS=""
if [[ "${1:-}" == "--try" ]]; then
  TRY_SECONDS="${2:-}"
  [[ "${TRY_SECONDS}" =~ ^[0-9]+$ ]] || { echo "usage: $0 --try <seconds> <ip/prefix | dhcp> ..." >&2; exit 64; }
  shift 2
fi
NEW_CIDR="${1:-}"
CONFIG_FILE="/etc/go-euc/config.env"
PENDING_FILE="/run/go-euc/network-pending.json"
CONFIRM_FILE="/run/go-euc/network-confirmed"
BACKUP_DIR="/var/lib/go-euc/network-backup"
NETPLAN_FILE="/etc/netplan/99-go-euc-appliance.yaml"
DHCP_NETPLAN_FILE="/etc/netplan/01-go-euc-dhcp.yaml"

if [[ "${NEW_CIDR}" != "dhcp" && ! "${NEW_CIDR}" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}/([0-9]|[12][0-9]|3[0-2])$ ]]; then
  echo "usage: $0 <ip/prefix> [gateway] [dns-servers-comma-separated]   e.g. $0 192.168.10.50/24" >&2
  echo "       $0 dhcp" >&2
  exit 64
fi

iface="$(ip route | awk '/^default/ {print $5; exit}')"
[[ -n "${iface}" ]] || iface="$(ip -o -4 addr show scope global | awk '$2 != "docker0" && $2 !~ /^(br-|veth)/ {print $2; exit}')"
gateway="${2:-$(ip route | awk '/^default/ {print $3; exit}')}"
dns="${3:-$(resolvectl dns "${iface}" 2>/dev/null | awk -F': ' 'NF>1 {print $2}' | tr ' ' ',' | sed 's/,$//')}"
old_cidr="$(ip -4 -o addr show dev "${iface}" scope global | awk '{print $4; exit}')"

# The settings as they are, to put back (--try).
rm -rf "${BACKUP_DIR}"; mkdir -p "${BACKUP_DIR}"; chmod 700 "${BACKUP_DIR}"
for f in "${CONFIG_FILE}" "${NETPLAN_FILE}" "${DHCP_NETPLAN_FILE}"; do
  [[ -f "${f}" ]] && cp -p "${f}" "${BACKUP_DIR}/$(basename "${f}")"
done
if [[ -n "${TRY_SECONDS}" ]]; then
  mkdir -p /run/go-euc
  rm -f "${CONFIRM_FILE}"
  printf '{"until": %s, "old": "%s", "to": "%s", "applied": false}\n' "$(( $(date +%s) + TRY_SECONDS + 120 ))" "${old_cidr%/*}" "${NEW_CIDR%/*}" > "${PENDING_FILE}"
fi

# Puts the backed-up settings back (a failed change, or --try without a confirmation).
restore_old() {
  local f
  echo "[change-ip] Putting the previous network settings back (${old_cidr:-none})."
  for f in "${CONFIG_FILE}" "${NETPLAN_FILE}" "${DHCP_NETPLAN_FILE}"; do
    if [[ -f "${BACKUP_DIR}/$(basename "${f}")" ]]; then
      cp -p "${BACKUP_DIR}/$(basename "${f}")" "${f}"
    else
      rm -f "${f}"
    fi
  done
  netplan generate || true
  netplan apply || true
  sleep 5
  rm -f "${PENDING_FILE}"
  /usr/local/bin/go-euc-address-changed.sh || true
}

if [[ "${NEW_CIDR}" == "dhcp" ]]; then
  echo "[change-ip] ${iface}: ${old_cidr:-none} -> DHCP"
  touch "${CONFIG_FILE}"; chmod 600 "${CONFIG_FILE}"
  tmp="$(mktemp)"
  grep -Ev '^(APPLIANCE_NET_MODE|APPLIANCE_STATIC_IP_CIDR|APPLIANCE_GATEWAY|APPLIANCE_DNS|APPLIANCE_NET_IFACE)=' "${CONFIG_FILE}" > "${tmp}" || true
  {
    printf 'APPLIANCE_NET_IFACE=%q\n' "${iface}"
    printf 'APPLIANCE_NET_MODE=dhcp\n'
  } >> "${tmp}"
  install -m 600 "${tmp}" "${CONFIG_FILE}"; rm -f "${tmp}"
  # Same file as the image build and first boot write.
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
  rm -f "${NETPLAN_FILE}"
  netplan generate
  netplan apply
  new_ip=""
  for _ in $(seq 1 30); do
    new_ip="$(ip -4 -o addr show dev "${iface}" scope global | awk '{print $4; exit}')"
    [[ -n "${new_ip}" ]] && break
    sleep 2
  done
  [[ -n "${new_ip}" ]] || { echo "[change-ip] ERROR: no address from DHCP on ${iface} after 60 s (go-euc-change-ip <ip/prefix> sets a static one)" >&2; restore_old; exit 1; }
  echo "[change-ip] DHCP gave ${new_ip}"
  NEW_CIDR="${new_ip}"
else
  echo "[change-ip] ${iface}: ${old_cidr:-none} -> ${NEW_CIDR}, gateway ${gateway:-none}, DNS ${dns:-none}"
  if [[ "${NEW_CIDR%/*}" != "${old_cidr%/*}" ]] && ping -c1 -W2 "${NEW_CIDR%/*}" >/dev/null 2>&1; then
    echo "[change-ip] ERROR: ${NEW_CIDR%/*} already answers on the network. Shut the device using it down first." >&2
    rm -f "${PENDING_FILE}"
    exit 1
  fi

  # config.env (shell-quoted, keeps every other setting).
  touch "${CONFIG_FILE}"; chmod 600 "${CONFIG_FILE}"
  tmp="$(mktemp)"
  grep -Ev '^(APPLIANCE_NET_MODE|APPLIANCE_STATIC_IP_CIDR|APPLIANCE_GATEWAY|APPLIANCE_DNS|APPLIANCE_NET_IFACE)=' "${CONFIG_FILE}" > "${tmp}" || true
  {
    printf 'APPLIANCE_NET_IFACE=%q\n' "${iface}"
    printf 'APPLIANCE_NET_MODE=static\n'
    printf 'APPLIANCE_STATIC_IP_CIDR=%q\n' "${NEW_CIDR}"
    printf 'APPLIANCE_GATEWAY=%q\n' "${gateway}"
    printf 'APPLIANCE_DNS=%q\n' "${dns}"
  } >> "${tmp}"
  install -m 600 "${tmp}" "${CONFIG_FILE}"; rm -f "${tmp}"

  # netplan (same layout as first boot writes).
  dns_yaml="$(tr ',' '\n' <<<"${dns}" | sed '/^$/d; s/.*/"&"/' | paste -sd',' - | sed 's/,/, /g')"
  {
    echo "network:"
    echo "  version: 2"
    echo "  ethernets:"
    echo "    ${iface}:"
    echo "      dhcp4: false"
    echo "      addresses:"
    echo "        - ${NEW_CIDR}"
    if [[ -n "${gateway}" ]]; then
      echo "      routes:"
      echo "        - to: default"
      echo "          via: ${gateway}"
    fi
    if [[ -n "${dns_yaml}" ]]; then
      echo "      nameservers:"
      echo "        addresses: [${dns_yaml}]"
    fi
  } > "${NETPLAN_FILE}"
  chmod 600 "${NETPLAN_FILE}"
  # A static address replaces DHCP: netplan would otherwise also run DHCP on the interface.
  rm -f "${DHCP_NETPLAN_FILE}" /etc/netplan/01-go-euc-bootstrap-dhcp.yaml
  netplan generate
  netplan apply
  sleep 3

  if ! grep -qxF "${NEW_CIDR}" <<<"$(ip -4 -o addr show dev "${iface}" scope global | awk '{print $4}')"; then
    echo "[change-ip] ERROR: ${iface} has $(ip -4 -o addr show dev "${iface}" scope global | awk '{print $4}' | paste -sd' ' -) after netplan apply, not ${NEW_CIDR}" >&2
    restore_old
    exit 1
  fi
  echo "[change-ip] address applied: ${NEW_CIDR}"
fi

# Everything that embeds the address.
/usr/local/bin/go-euc-address-changed.sh --from "${old_cidr%/*}" || true

if [[ -n "${TRY_SECONDS}" ]]; then
  # Live now: a confirmation counts from here on (the web page can only send one if it reaches the new address).
  rm -f "${CONFIRM_FILE}"
  printf '{"until": %s, "old": "%s", "to": "%s", "applied": true}\n' "$(( $(date +%s) + TRY_SECONDS ))" "${old_cidr%/*}" "${NEW_CIDR%/*}" > "${PENDING_FILE}"
  echo "[change-ip] Waiting ${TRY_SECONDS} s for the change to be confirmed from https://${NEW_CIDR%/*}/ ..."
  for _ in $(seq 1 "${TRY_SECONDS}"); do
    [[ -f "${CONFIRM_FILE}" ]] && break
    sleep 1
  done
  if [[ ! -f "${CONFIRM_FILE}" ]]; then
    echo "[change-ip] Not confirmed in ${TRY_SECONDS} s."
    restore_old
    exit 1
  fi
  rm -f "${PENDING_FILE}" "${CONFIRM_FILE}"
  echo "[change-ip] Confirmed."
fi

https_port="$(sed -n 's/^APPLIANCE_HTTPS_PORT=//p' /etc/go-euc/config.env 2>/dev/null | tail -1)"
web="https://${NEW_CIDR%/*}"; [[ "${https_port:-443}" != 443 ]] && web="${web}:${https_port}"
echo "[change-ip] Done. The appliance is now at ${web}/"
echo "[change-ip] Windows machines need Telegraf configs from the new address (${web}/telegraf/)."
