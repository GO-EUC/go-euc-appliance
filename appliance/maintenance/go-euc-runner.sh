#!/usr/bin/env bash
# GO-EUC appliance: the self-hosted GitHub Actions runner that runs benchmarkle's on-prem jobs (Nutanix CE image
# builds, scenarios and cleanup) in a container.
#
#   go-euc-runner.sh build                         build the runner image (tools only) from /opt/go-euc-installer/runner
#   go-euc-runner.sh image                         create the state folders and build the image if it isn't there yet
#   go-euc-runner.sh register <owner/repo> <env>   register the runner (labels benchmarkle, benchmarkle-<env>) and
#                                                  start it; the registration token arrives on stdin, never as an argument
#   go-euc-runner.sh unregister                    stop the runner and remove it from GitHub; the removal token arrives
#                                                  on stdin (empty: only the local registration is removed)
#   go-euc-runner.sh start | stop | restart
#   go-euc-runner.sh status                        JSON: image, container state, registration
#
# The GitHub token itself never reaches this script or the container: go-euc-benchmarkle.py asks GitHub for the
# short-lived registration or removal token and pipes it in. The runner keeps its own credentials in the volume.
#
# Host paths:
#   /var/lib/go-euc/runner     the runner agent, its registration and its work folder (/runner in the container);
#                              the agent updates itself here, so it survives an image rebuild
#   /var/lib/go-euc/tfstate    Terraform state of every Nutanix scenario (TF_STATE_DIR, same path in the container);
#                              a leftover folder means VMs may still exist, so it is never removed here
#   /run/go-euc-claude         the socket on which a job asks this appliance's Claude for the conclusion of an analysis
#                              (go-euc-claude-analysis.socket, same path in the container). The Claude token and the
#                              Docker socket stay out of the container

set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  exec sudo "$0" "$@"
fi

IMAGE=go-euc/benchmarkle-runner:latest
CONTAINER=go-euc-runner
CONTEXT=/opt/go-euc-installer/runner
DATA=/var/lib/go-euc/runner
STATE=/var/lib/go-euc/tfstate
CLAUDE_SOCKET_DIR=/run/go-euc-claude
META="${DATA}/go-euc-runner.json"
RUNNER_UID=1001

die() { echo "[runner] $*" >&2; exit 1; }
log() { echo "[runner] $*" >&2; }

image_exists() { docker image inspect "${IMAGE}" >/dev/null 2>&1; }
container_state() {
  local state
  state="$(docker inspect -f '{{.State.Status}}' "${CONTAINER}" 2>/dev/null)" || state=""
  echo "${state:-none}"
}

prepare_dirs() {
  install -d -m 0750 -o "${RUNNER_UID}" -g "${RUNNER_UID}" "${DATA}"
  install -d -m 0750 -o "${RUNNER_UID}" -g "${RUNNER_UID}" "${STATE}"
}

cmd_build() {
  [[ -f "${CONTEXT}/Dockerfile" ]] || die "no ${CONTEXT}/Dockerfile"
  log "building ${IMAGE} (a few minutes)"
  docker build --pull -t "${IMAGE}" "${CONTEXT}"
}

# The runner agent in the volume: the latest release, checked against the digest GitHub publishes for the asset
install_agent() {
  [[ -x "${DATA}/config.sh" ]] && return 0
  local release asset url digest tmp
  release="$(curl -fsSL --retry 3 https://api.github.com/repos/actions/runner/releases/latest)"
  asset="$(jq -c '[.assets[] | select(.name | test("^actions-runner-linux-x64-[0-9.]+\\.tar\\.gz$"))][0]' <<<"${release}")"
  [[ "${asset}" != null ]] || die "no linux-x64 runner in the latest actions/runner release"
  url="$(jq -r .browser_download_url <<<"${asset}")"
  digest="$(jq -r '.digest // empty' <<<"${asset}" | sed 's/^sha256://')"
  if [[ -z "${digest}" ]]; then
    digest="$(jq -r .body <<<"${release}" | sed -n 's/.*<!-- BEGIN SHA linux-x64 -->\([0-9a-f]\{64\}\)<!-- END SHA linux-x64 -->.*/\1/p' | head -n1)"
  fi
  [[ -n "${digest}" ]] || die "no SHA-256 published for ${url}"
  # Cleaned up explicitly: a RETURN trap would stay set and fire again on later returns, where tmp is gone (set -u)
  tmp="$(mktemp -d)"
  log "downloading $(basename "${url}")"
  if ! curl -fsSL --retry 3 -o "${tmp}/runner.tar.gz" "${url}"; then rm -rf "${tmp}"; die "could not download ${url}"; fi
  if ! echo "${digest}  ${tmp}/runner.tar.gz" | sha256sum -c --quiet -; then rm -rf "${tmp}"; die "checksum mismatch for ${url}"; fi
  tar -xzf "${tmp}/runner.tar.gz" -C "${DATA}"
  rm -rf "${tmp}"
  chown -R "${RUNNER_UID}:${RUNNER_UID}" "${DATA}"
}

run_once() {
  # A throwaway container from the runner image with the volume mounted, as the runner user
  docker run --rm -i --user "${RUNNER_UID}" -v "${DATA}:/runner" -w /runner "$@"
}

cmd_start() {
  [[ -f "${DATA}/.runner" ]] || die "not registered yet"
  image_exists || cmd_build
  if [[ "$(container_state)" != none ]]; then docker rm -f "${CONTAINER}" >/dev/null; fi
  systemctl start go-euc-claude-analysis.socket 2>/dev/null || log "no Claude socket: analyses on this runner use the API"
  # The folder, not the socket: it survives a restart of the socket unit, and at boot Docker can be first
  docker run -d --name "${CONTAINER}" --hostname "${CONTAINER}" --restart unless-stopped \
    -v "${DATA}:/runner" -v "${STATE}:${STATE}" -v "${CLAUDE_SOCKET_DIR}:${CLAUDE_SOCKET_DIR}:ro" "${IMAGE}" >/dev/null
  log "started"
}

cmd_stop() {
  if [[ "$(container_state)" != none ]]; then docker rm -f "${CONTAINER}" >/dev/null; log "stopped"; fi
}

cmd_register() {
  local repo="${1:-}" env="${2:-}" token name labels
  [[ "${repo}" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || die "usage: register <owner/repo> <environment>"
  [[ "${env}" =~ ^[a-z0-9][a-z0-9-]{0,29}$ ]] || die "the environment must be a slug (a-z 0-9 -, max 30)"
  IFS= read -r token || true
  [[ -n "${token}" ]] || die "no registration token on stdin"
  prepare_dirs
  image_exists || cmd_build
  install_agent
  cmd_stop
  # A new registration replaces the old one (another environment or repository): drop the local credentials first
  rm -f "${DATA}/.runner" "${DATA}/.credentials" "${DATA}/.credentials_rsaparams"
  # One runner per environment: named after it, so --replace never takes over another person's runner
  name="go-euc-${env}"
  labels="benchmarkle,benchmarkle-${env}"
  # ACTIONS_RUNNER_INPUT_TOKEN: config.sh reads the token from the environment, so it is never on a command line
  ACTIONS_RUNNER_INPUT_TOKEN="${token}" run_once -e ACTIONS_RUNNER_INPUT_TOKEN "${IMAGE}" \
    ./config.sh --unattended --replace --url "https://github.com/${repo}" --name "${name}" \
      --labels "${labels}" --work _work >&2 \
    || die "registration failed"
  jq -n --arg repo "${repo}" --arg env "${env}" --arg name "${name}" --arg labels "self-hosted,${labels}" \
    --arg at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" '{repo: $repo, environment: $env, name: $name, labels: ($labels | split(",")), registered: $at}' \
    >"${META}"
  cmd_start
}

cmd_unregister() {
  local token=""
  IFS= read -r token || true
  cmd_stop
  if [[ -f "${DATA}/.runner" ]]; then
    if [[ -n "${token}" ]]; then
      ACTIONS_RUNNER_INPUT_TOKEN="${token}" run_once -e ACTIONS_RUNNER_INPUT_TOKEN "${IMAGE}" ./config.sh remove >&2 \
        || log "GitHub did not accept the removal: delete the runner under Settings > Actions > Runners"
    fi
    rm -f "${DATA}/.runner" "${DATA}/.credentials" "${DATA}/.credentials_rsaparams"
  fi
  rm -f "${META}"
  log "unregistered"
}

cmd_status() {
  local created="" meta="{}"
  image_exists && created="$(docker image inspect -f '{{.Created}}' "${IMAGE}")"
  [[ -f "${META}" && -f "${DATA}/.runner" ]] && meta="$(cat "${META}")"
  jq -n --arg created "${created}" --arg state "$(container_state)" --argjson meta "${meta}" \
    --arg state_dir "${STATE}" --argjson folders "$(find "${STATE}" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | wc -l)" \
    '{image: ($created != ""), image_created: (if $created == "" then null else $created end), container: $state,
      registered: ($meta | has("name")), runner: $meta, state_dir: $state_dir, state_folders: $folders}'
}

case "${1:-}" in
  build) cmd_build ;;
  image) prepare_dirs; image_exists || cmd_build ;;
  register) shift; cmd_register "$@" ;;
  unregister) cmd_unregister ;;
  start) cmd_start ;;
  stop) cmd_stop ;;
  restart) cmd_stop; cmd_start ;;
  status) cmd_status ;;
  *) sed -n '2,14p' "$0" >&2; exit 2 ;;
esac
