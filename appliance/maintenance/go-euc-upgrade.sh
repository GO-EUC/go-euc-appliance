#!/usr/bin/env bash
# The containers' part of the full appliance update (go-euc-appliance-update.sh, and the older daily
# go-euc-upgrade.timer). Each image follows its line (/opt/go-euc-installer/images.json): go-euc-containers.py
# makes a restore point first, updates one container at a time, and rolls back a container that doesn't come back.

set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "[upgrade] Please run as root." >&2
  exit 1
fi

exec /usr/bin/python3 /usr/local/bin/go-euc-containers.py update
