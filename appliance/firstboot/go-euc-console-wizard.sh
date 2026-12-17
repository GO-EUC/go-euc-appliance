#!/usr/bin/env bash

set -euo pipefail

CONFIG_FILE="/etc/go-euc/config.env"
MARKER_FILE="/var/lib/go-euc/console-config.done"

if [[ "${EUID}" -ne 0 ]]; then
  exec sudo /usr/local/bin/go-euc-console-wizard.sh "$@"
fi

mkdir -p /etc/go-euc /var/lib/go-euc

detect_iface() {
  local iface=""
  iface="$(ip route 2>/dev/null | awk '/^default/ {print $5; exit}')"
  if [[ -n "${iface}" ]]; then
    printf '%s' "${iface}"
    return
  fi
  iface="$(ip -o link show 2>/dev/null | awk -F': ' '$2 != "lo" {print $2; exit}')"
  printf '%s' "${iface}"
}

DEFAULT_HOSTNAME="$(hostname 2>/dev/null || echo goeuc-appliance)"
DEFAULT_IFACE="$(detect_iface)"
# The DNS servers DHCP gave (resolv.conf only shows the local stub 127.0.0.53).
DEFAULT_DNS="$(resolvectl dns 2>/dev/null | awk -F': ' 'NF>1 && $2 != "" {print $2}' | tr ' ' '\n' | grep -v '^$' | sort -u | paste -sd',' -)"
[[ -n "${DEFAULT_DNS}" ]] || DEFAULT_DNS="$(awk '/^nameserver/ && $2 != "127.0.0.53" {print $2}' /etc/resolv.conf 2>/dev/null | paste -sd',' -)"

echo
echo "GO-EUC first login configuration wizard"
echo "Provide hostname and network details for this appliance."
echo

read -r -p "Hostname [${DEFAULT_HOSTNAME}]: " APPLIANCE_NAME
APPLIANCE_NAME="${APPLIANCE_NAME:-${DEFAULT_HOSTNAME}}"

read -r -p "Network interface [${DEFAULT_IFACE}]: " APPLIANCE_NET_IFACE
APPLIANCE_NET_IFACE="${APPLIANCE_NET_IFACE:-${DEFAULT_IFACE}}"

# DHCP is the default: the appliance asked for an address as soon as it booted.
DHCP_IP="$(ip -4 -o addr show dev "${APPLIANCE_NET_IFACE}" scope global 2>/dev/null | awk '{print $4; exit}')"
if [[ -n "${DHCP_IP}" ]]; then
  echo "DHCP gave this appliance ${DHCP_IP%/*}. Keep DHCP, or set a static address."
  echo "(With DHCP, a reservation for this VM's MAC address in your DHCP server keeps the address the same.)"
else
  echo "No address from DHCP on ${APPLIANCE_NET_IFACE} yet (is there a DHCP server on this network?)."
fi
while true; do
  read -r -p "IPv4 address: dhcp or static [dhcp]: " APPLIANCE_NET_MODE
  APPLIANCE_NET_MODE="$(tr '[:upper:]' '[:lower:]' <<<"${APPLIANCE_NET_MODE:-dhcp}")"
  case "${APPLIANCE_NET_MODE}" in
    dhcp|d) APPLIANCE_NET_MODE="dhcp"; break ;;
    static|s) APPLIANCE_NET_MODE="static"; break ;;
  esac
  echo "Answer dhcp or static."
done

APPLIANCE_STATIC_IP_CIDR=""
APPLIANCE_GATEWAY=""
APPLIANCE_DNS=""
if [[ "${APPLIANCE_NET_MODE}" == "static" ]]; then
  while true; do
    read -r -p "Static IP (CIDR, e.g. 192.168.1.215/24): " APPLIANCE_STATIC_IP_CIDR
    if [[ "${APPLIANCE_STATIC_IP_CIDR}" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}/([0-9]|[12][0-9]|3[0-2])$ ]]; then
      break
    fi
    echo "Enter the address with its prefix, e.g. 192.168.1.215/24."
  done

  while true; do
    read -r -p "Gateway (e.g. 192.168.1.1): " APPLIANCE_GATEWAY
    if [[ -n "${APPLIANCE_GATEWAY}" ]]; then
      break
    fi
    echo "Gateway is required."
  done

  read -r -p "DNS servers comma-separated [${DEFAULT_DNS:-1.1.1.1,8.8.8.8}]: " APPLIANCE_DNS
  APPLIANCE_DNS="${APPLIANCE_DNS:-${DEFAULT_DNS:-1.1.1.1,8.8.8.8}}"
fi

echo
echo "Appliance login user is: goeucadmin"
echo "This account is also the login for the appliance web page (https://<appliance>/)."
echo "The default password must be replaced (minimum 8 characters)."
while true; do
  read -r -s -p "Enter new goeucadmin password: " APPLIANCE_LOGIN_PASSWORD
  echo
  if [[ "${#APPLIANCE_LOGIN_PASSWORD}" -lt 8 ]]; then
    echo "Password must be at least 8 characters."
    continue
  fi
  if [[ "${APPLIANCE_LOGIN_PASSWORD}" == "goeucadmin" ]]; then
    echo "Choose a password other than the default."
    continue
  fi

  read -r -s -p "Confirm new password: " APPLIANCE_LOGIN_PASSWORD_CONFIRM
  echo
  if [[ "${APPLIANCE_LOGIN_PASSWORD}" == "${APPLIANCE_LOGIN_PASSWORD_CONFIRM}" ]]; then
    break
  fi
  echo "Passwords do not match. Try again."
  APPLIANCE_LOGIN_PASSWORD=""
done

TMP_FILE="$(mktemp /tmp/go-euc-config-XXXXXX)"
if [[ -f "${CONFIG_FILE}" ]]; then
  grep -Ev '^(APPLIANCE_NAME|APPLIANCE_HOSTNAME|APPLIANCE_NET_IFACE|APPLIANCE_NET_MODE|APPLIANCE_STATIC_IP_CIDR|APPLIANCE_GATEWAY|APPLIANCE_DNS|APPLIANCE_LOGIN_PASSWORD)=' "${CONFIG_FILE}" > "${TMP_FILE}" || true
fi

# config.env is sourced by root scripts: shell-quote every value with %q.
{
  printf 'APPLIANCE_NAME=%q\n' "${APPLIANCE_NAME}"
  printf 'APPLIANCE_NET_IFACE=%q\n' "${APPLIANCE_NET_IFACE}"
  printf 'APPLIANCE_NET_MODE=%q\n' "${APPLIANCE_NET_MODE}"
  printf 'APPLIANCE_STATIC_IP_CIDR=%q\n' "${APPLIANCE_STATIC_IP_CIDR}"
  printf 'APPLIANCE_GATEWAY=%q\n' "${APPLIANCE_GATEWAY}"
  printf 'APPLIANCE_DNS=%q\n' "${APPLIANCE_DNS}"
  printf 'APPLIANCE_LOGIN_PASSWORD=%q\n' "${APPLIANCE_LOGIN_PASSWORD}"
} >> "${TMP_FILE}"

mv "${TMP_FILE}" "${CONFIG_FILE}"
chmod 600 "${CONFIG_FILE}"
date -u +"%Y-%m-%dT%H:%M:%SZ" > "${MARKER_FILE}"
chmod 600 "${MARKER_FILE}"

echo
echo "Configuration saved to ${CONFIG_FILE}"
echo "System will reboot to apply settings and continue appliance setup."
sleep 3
reboot
