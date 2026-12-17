#!/usr/bin/env bash
# Console wizard check (see testing/README.md). Runs a sandboxed copy of
# /usr/local/bin/go-euc-console-wizard.sh with scripted answers: paths are redirected to a temp
# dir and the final reboot is disabled, so the appliance is not changed.
# Run as root on the appliance: ssh ... 'sudo bash -s' < wizard_check.sh

set -u
pass=0; fail=0
ok()  { echo "PASS  $*"; pass=$((pass + 1)); }
bad() { echo "FAIL  $*"; fail=$((fail + 1)); }

T="$(mktemp -d)"
trap 'rm -rf "${T}"' EXIT
sed -e "s|^CONFIG_FILE=.*|CONFIG_FILE=\"${T}/config.env\"|" \
    -e "s|^MARKER_FILE=.*|MARKER_FILE=\"${T}/console-config.done\"|" \
    -e 's|^reboot$|echo REBOOT-SKIPPED|' \
    -e 's|^sleep 3$|:|' \
    /usr/local/bin/go-euc-console-wizard.sh > "${T}/wizard.sh"

GOOD_PW="Str0ng pass\$word'x"
PASSWORDS=("short" "goeucadmin" "${GOOD_PW}" "different" "${GOOD_PW}" "${GOOD_PW}")

echo "===== static address"
# hostname, interface (default), network mode (an invalid answer, then static), static IP (blank and without a
# prefix -> re-asked), gateway, DNS (default), passwords: too short, the default, a mismatch, then a valid one confirmed.
answers="$(printf '%s\n' "wizard-test" "" "foo" "static" "" "10.9.8.7" "10.9.8.7/24" "10.9.8.1" "" "${PASSWORDS[@]}")"
out="$(bash "${T}/wizard.sh" <<<"${answers}" 2>&1)"

grep -q "Answer dhcp or static" <<<"${out}" && ok "an invalid network mode is rejected" || bad "invalid network mode not rejected"
[[ "$(grep -c "Enter the address with its prefix" <<<"${out}")" -eq 2 ]] && ok "blank static IP and one without a prefix are rejected" || bad "static IP validation"
grep -q "at least 8 characters" <<<"${out}" && ok "short password rejected" || bad "short password not rejected"
grep -q "other than the default" <<<"${out}" && ok "default password rejected" || bad "default password not rejected"
grep -q "Passwords do not match" <<<"${out}" && ok "password mismatch rejected" || bad "password mismatch not rejected"
grep -q "REBOOT-SKIPPED" <<<"${out}" && ok "wizard completed" || bad "wizard did not complete: $(tail -3 <<<"${out}" | tr '\n' ' ')"
[[ -f "${T}/console-config.done" ]] && ok "marker written" || bad "marker missing"
[[ "$(stat -c %a "${T}/config.env" 2>/dev/null)" == 600 ]] && ok "config.env mode 600" || bad "config.env mode $(stat -c %a "${T}/config.env" 2>/dev/null)"
(
  # shellcheck source=/dev/null
  source "${T}/config.env"
  [[ "${APPLIANCE_LOGIN_PASSWORD}" == "${GOOD_PW}" ]] || exit 1
  [[ "${APPLIANCE_NAME}" == "wizard-test" && "${APPLIANCE_NET_MODE}" == "static" && "${APPLIANCE_STATIC_IP_CIDR}" == "10.9.8.7/24" && "${APPLIANCE_GATEWAY}" == "10.9.8.1" && -n "${APPLIANCE_DNS}" ]] || exit 1
) && ok "config.env round-trips values (static, password with space, \$ and ')" || bad "config.env values wrong after sourcing"
grep -q "127.0.0.53" "${T}/config.env" && bad "DNS default is the local stub 127.0.0.53" || ok "DNS default is not the local stub"

echo "===== DHCP (the default)"
rm -f "${T}/config.env" "${T}/console-config.done"
answers="$(printf '%s\n' "wizard-dhcp" "" "" "${GOOD_PW}" "${GOOD_PW}")"
out="$(bash "${T}/wizard.sh" <<<"${answers}" 2>&1)"
grep -q "REBOOT-SKIPPED" <<<"${out}" && ok "wizard completed with DHCP" || bad "wizard did not complete with DHCP: $(tail -3 <<<"${out}" | tr '\n' ' ')"
grep -q "Static IP" <<<"${out}" && bad "DHCP still asked for a static IP" || ok "DHCP asks no static IP, gateway or DNS"
grep -qE "DHCP gave this appliance|No address from DHCP" <<<"${out}" && ok "the wizard shows the DHCP address (or its absence)" || bad "no DHCP address shown"
(
  # shellcheck source=/dev/null
  source "${T}/config.env"
  [[ "${APPLIANCE_NAME}" == "wizard-dhcp" && "${APPLIANCE_NET_MODE}" == "dhcp" && -z "${APPLIANCE_STATIC_IP_CIDR}" && -z "${APPLIANCE_GATEWAY}" ]] || exit 1
) && ok "config.env: APPLIANCE_NET_MODE=dhcp, no static address" || bad "config.env values wrong for DHCP"

echo "===== result: ${pass} passed, ${fail} failed"
[[ "${fail}" -eq 0 ]]
