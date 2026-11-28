# Lessons learned

Things that cost time while building and testing the appliance, and how to avoid them. Read this before changing the appliance scripts, the nginx configuration or the test setup. [docs/development.md](docs/development.md) covers building and releasing; [testing/README.md](testing/README.md) covers the test runs.

## Working on this repo

- **The repo is public: never commit a secret.** A file holding a hypervisor admin credential was once committed and pushed, and `dev` had to be rewritten to remove it. Since then:
  - stage files by name, never `git add -A` or `git add .`;
  - before every commit, search the staged diff (`git diff --cached`) for the actual values in your local test settings (`~/.goeuc-test/`). Report which setting matched, never the value;
  - keep lab IP addresses and host names out of docs; use example addresses such as `192.168.1.50` and `goeuc.example.com`;
  - if a secret does get pushed, rotate it. Rewriting history doesn't help with copies that were already fetched.
- **Keep designs simple.** Offer one default path and at most one alternative. External access is a good example: a design with several access modes was dropped in favour of "landing page behind the appliance login, other services on their own logins, router forwards 80/443 to the appliance", plus an optional alternative port pair.
- **Changes reach `main` through pull requests.** Releases are created only on request (see [Releasing](docs/development.md#releasing)).

## Testing

- **Test on a real deployment, not only with `bash -n`.** Most bugs below only showed up on a deployed appliance. `testing/` deploys to Nutanix AHV unattended and runs the checks.
- **Hot-deploy before a full build.** Copy changed scripts onto an existing test appliance (`/usr/local/bin/`), restart the service involved, and run the relevant checks. A CI build plus deployment takes 40+ minutes; this takes one.
- **Know what an older appliance lacks.** On a hot-patched appliance, checks for files written by first boot can fail because they come from the older first boot. Note these, then confirm them on a fresh build.
- **`bash -n a.sh b.sh` only checks `a.sh`.** The other names are passed to it as arguments. Check one file per call.
- **zsh doesn't split `$VAR` into words.** `SSH="ssh -i key host"; $SSH cmd` fails in zsh. Use `bash -c '...'` and arrays: `SSH=(ssh -i key host); "${SSH[@]}" cmd`.
- **Make checks prove who answered.** A 401 from `/api/v2/write` could be InfluxDB or the appliance login. The check also looks for InfluxDB's `"code":"unauthorized"` body.

## nginx

- **The nginx config is bind-mounted as a single file.** Docker mounts the file's inode, so replacing the file (`install`, `mv`, `sed -i`) leaves the container reading the old content. Rewrite it in place (`cat > file`, or Python `open(path, "r+")` + `truncate()`), or recreate the container.
- **InfluxDB has no base path.** `INFLUXD_HTTP_BASE_PATH` is ignored. `/influx/` works because nginx strips the prefix (API only). The InfluxDB web UI needs the root of a host:port, so nginx serves it on 8086. Tools that take a host and port instead of a URL (OBUX, client libraries) use `/api/v2/` on the web port.
- **Portainer under `/portainer/`** needs the prefix stripped and WebSocket headers for container consoles.
- **A folder without an index file returns 403** unless `autoindex on;` is set (the `/telegraf/` bug in the first v2.0 build).
- **Reach host services through a Unix socket.** nginx in Docker couldn't reliably reach the API backend on the host over TCP (502). It uses `/opt/influx-grafana/run/api.sock`, shared with the container's group.
- **A request can't restart the server that carries it.** `POST /api/ports` schedules the port change as a separate systemd unit a few seconds later (`systemd-run --on-active=3`), answers first, and the page then moves to the new address.
- **Writes need room.** Proxmox Metric Server sends batches up to 25 MB; `/influx/` allows 32 MB. Any reverse proxy in front needs the same.

## Services and images

- **Telegraf 1.38+ is strict about environment variables.** They're only substituted inside quoted strings, and the value is inserted as-is. Booleans can't come from the environment, so the configs use a placeholder that is replaced when the config is rendered.
- **Portainer 2.45 locks itself** if the admin isn't created within 5 minutes. Initialising the admin needs the `X-Setup-Token` from the container log (`setup_token=`).
- **Grafana v2 dashboard exports** aren't accepted by file provisioning as they are; `go-euc-grafana-dashboards.py` wraps them.
- **File modes inside `Dashboards.zip` matter.** One dashboard was packed with mode 0600 and Grafana couldn't read it. Pack with 644, and extract with `chmod -R a+rX`.
- **The Ubuntu cloud image disables SSH passwords** in `/etc/ssh/sshd_config.d/60-cloudimg-settings.conf`. The appliance's drop-in `10-go-euc.conf` sorts first and wins (sshd keeps the first value it reads).
- **Internet checks must fail fast.** Sequential probes with long timeouts took about 12 minutes to report "no internet". Probes now run in parallel with a 2-minute deadline.
- **Restarts look like errors.** `go-euc-status` ignores InfluxDB errors in the 2 minutes after a container restart.
- **`influx restore` into another org** needs both `--org <old>` and `--new-org <new>`.

## Ports and addresses

- **Keep the address in one place.** The web ports live in `/etc/go-euc/config.env` (`APPLIANCE_HTTP_PORT`, `APPLIANCE_HTTPS_PORT`). Everything that prints or embeds the appliance URL builds it from there, dropping `:443`. That covers first boot, the Telegraf configs, `config.txt`, `go-euc-status`, `go-euc-change-ip` and `go-euc-migrate`. When you add something that shows the address, add it to `go-euc-set-ports` as well. The address *handed to clients* (Telegraf, Proxmox, Grafana's links) comes from one helper, `go-euc-public-url.sh`: host name override, then the Let's Encrypt domain, then the IP. Use it rather than working the address out again.
- **Ports are forwarded one-to-one.** The alternative ports exist for when 80/443 are already taken on the public address, so the router forwards external 8080/4443 to the same ports, and every address, including the Let's Encrypt domain, carries `:4443`. Let's Encrypt still validates on port 80, which can't be changed.
- **When rewriting an address, match whole values.** `192.168.1.13` must not match inside `192.168.1.130`, and a port rewrite of `https://<ip>` must leave `:8086` and `:9443` alone.

## benchmarkle

The landing page's Testing section depends on [GO-EUC/benchmarkle](https://github.com/GO-EUC/benchmarkle), a separate repository that changes on its own schedule. Nothing breaks at build time when it changes: the appliance only finds out when someone runs a test.

- **Check benchmarkle before every major release, and stop if something here needs amending.** List what changed on its `main` since the last appliance release:

  ```bash
  git fetch --tags -q
  since="$(git log -1 --format=%cI "$(git tag -l 'v*' --sort=-v:refname | head -1)")"   # newest release tag (may not be on dev)
  gh api "repos/GO-EUC/benchmarkle/commits?sha=main&since=${since}" --jq '.[] | .sha[0:7] + " " + (.commit.message | split("\n")[0])'
  ```

  Then compare what the appliance relies on (all in `appliance/maintenance/go-euc-benchmarkle.py`):

  | In benchmarkle | The appliance's copy |
  |---|---|
  | `vars.*` and `secrets.*` in `.github/workflows/` | `ENV_VARS`, `ENV_SECRETS`, `AZURE_VARS`, and what `setup-environment` writes |
  | `research.yml` inputs (`environment`, `config`, `validate_only`, `analyse`) and its run name, which must contain `(<environment>)` | `cmd_run_research`, `recent_runs`, `cmd_run_progress` |
  | `scripts/Setup.ps1` parameters (`-Name`, `-Repo`, `-Location`) and the variables it writes | `cmd_azure_setup`, `AZURE_VARS` |
  | `ConvertTo-Slug` (environment names) | `slugify` |
  | Research file fields (`research.title`, `research.description`, `scenarios`, `vm_count`, `defaults`) | `research_files` |
  | `research/config.schema.json` (the Research Builder validates against it, live) | `schema_errors` / `schemaErrors` in `appliance/web/builder/builder.js` |
  | `docs/test-scenario-catalogue.md` layout: `## The base file` with a JSON block, `## n. Category`, `### n.n Title ✅/⚠️` with an *italic question*, a JSON fragment and `* ` caveats, and the *Not possible yet* table | `parse_catalogue` |
  | The guides and the schema as a whole (Ask Claude sends them to Claude as its instructions) | `GUIDE_PATHS` in `go-euc-benchmarkle.py`, `INSTRUCTIONS` in `go-euc-research-claude.py` |
  | Built-in defaults (`$SettingsDefaults` in `scripts/Benchmarkle.psm1`), the guide's checklist, the analysis rules (which settings are recorded, which bring disk metrics) and the 300-minute `run` job timeout | `BUILTIN_DEFAULTS`, and `SETTINGS`, `UNRECORDED`, `DISK_PROFILE`, `JOB_LIMIT_MIN`, `checks()` in `builder.js` |
  | The `INFLUX_URL`, `INFLUX_ORG` and `OBUX_EMAIL` overrides (README *Your own InfluxDB*) | `setup-environment` |

  If anything differs, **don't release**: amend the appliance (and `docs/testing-with-benchmarkle.md`), test it, and only then continue. Quick check: `git grep -hoE '(vars|secrets)\.[A-Z_][A-Z0-9_]*' origin/main -- .github | sort -u` in a benchmarkle clone must list nothing the appliance doesn't create.
- **Never test against a real environment with a real run.** Running `run-research` to check that it *refuses* started a paid research run once, because the environment had become complete in the meantime. Check readiness with `go-euc-benchmarkle status` (`environment.missing`, `azure.missing`), and use *Validate only* when a run is really needed.
