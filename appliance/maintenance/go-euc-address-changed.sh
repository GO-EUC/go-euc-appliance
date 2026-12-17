#!/usr/bin/env bash
# GO-EUC appliance: the address changed (DHCP gave a new one, or go-euc-change-ip set one), so refresh everything
# that embeds it: the config.txt local-subnet list and the sign-in's internal networks (go-euc-local-access.sh), the
# Telegraf downloads, config.txt, the install summary and the console banner.
#
#   go-euc-address-changed.sh                  refresh when the address differs from the last one recorded
#   go-euc-address-changed.sh --from <old-ip>  refresh from this old address (go-euc-change-ip)
#   go-euc-address-changed.sh --record         only record the current address (end of first boot)
#
# networkd-dispatcher runs it whenever an interface becomes routable
# (/etc/networkd-dispatcher/routable.d/50-go-euc-address-changed links here), so a new DHCP lease is picked up on its
# own. Before setup has finished it only records the address. Logs to the journal (tag go-euc-address).

set -uo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  exec sudo "$0" "$@"
fi

STATE_FILE="/var/lib/go-euc/address"
INSTALLED_MARKER="/var/lib/go-euc/.installed"

log() { logger -t go-euc-address -- "$*" 2>/dev/null || true; echo "[address] $*"; }

exec 9>/run/go-euc-address.lock
flock -w 300 9 || { log "another refresh is still running"; exit 0; }

iface="$(ip route 2>/dev/null | awk '/^default/ {print $5; exit}')"
[[ -n "${iface}" ]] || exit 0
new="$(ip -4 -o addr show dev "${iface}" scope global 2>/dev/null | awk '{print $4; exit}')"
new="${new%/*}"
[[ -n "${new}" ]] || exit 0

record() {
  mkdir -p "$(dirname "${STATE_FILE}")"
  printf '%s\n' "${new}" > "${STATE_FILE}.tmp" && mv "${STATE_FILE}.tmp" "${STATE_FILE}"
}

old="$(cat "${STATE_FILE}" 2>/dev/null || true)"
case "${1:-}" in
  --record) record; exit 0 ;;
  --from) old="${2:-}" ;;
esac

if [[ ! -f "${INSTALLED_MARKER}" || -z "${old}" ]]; then
  record  # setup still running, or the first run on an appliance from before this script: nothing to compare with
  exit 0
fi
[[ "${new}" == "${old}" ]] && exit 0

log "address changed on ${iface}: ${old} -> ${new}; refreshing what embeds it"

# Replace whole occurrences of the old address only (192.168.1.13 must not match 192.168.1.130).
replace_ip() {
  local file="$1" old_re=""
  [[ -f "${file}" ]] || return 0
  old_re="${old//./\\.}"
  sed -i -E "s/(^|[^0-9.])${old_re}([^0-9]|$)/\1${new}\2/g" "${file}"
}

/usr/local/bin/go-euc-local-access.sh >/dev/null || log "WARN: go-euc-local-access.sh failed"
/usr/local/bin/go-euc-publish-telegraf-config.sh >/dev/null || log "WARN: go-euc-publish-telegraf-config.sh failed"
for f in /etc/issue /opt/influx-grafana/public/config.txt /opt/influx-grafana/install-summary.txt; do
  replace_ip "${f}"
done
record
log "done: the appliance is now at ${new}"
