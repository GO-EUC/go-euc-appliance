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
- **S3 can't live under a path prefix.** Its requests are signed over host and path, so S3 storage has its own port (one bucket can be on the web port at its own unchanged path, `/go-euc/`; files opened there are on the appliance's own origin, so nginx adds `Content-Security-Policy: sandbox`), and nginx passes `Host` with the port (`$http_host`) and keeps headers with underscores (object metadata is signed too).
- **Writes need room.** Proxmox Metric Server sends batches up to 25 MB; `/influx/` allows 32 MB. Any reverse proxy in front needs the same.

## Services and images

- **Telegraf 1.38+ is strict about environment variables.** They're only substituted inside quoted strings, and the value is inserted as-is. Booleans can't come from the environment, so the configs use a placeholder that is replaced when the config is rendered.
- **Portainer 2.45 locks itself** if the admin isn't created within 5 minutes. Initialising the admin needs the `X-Setup-Token` from the container log (`setup_token=`).
- **Grafana v2 dashboard exports** aren't accepted by file provisioning as they are; `go-euc-grafana-dashboards.py` wraps them.
- **File modes inside `Dashboards.zip` matter.** One dashboard was packed with mode 0600 and Grafana couldn't read it. Pack with 644, and extract with `chmod -R a+rX`.
- **The Ubuntu cloud image disables SSH passwords** in `/etc/ssh/sshd_config.d/60-cloudimg-settings.conf`. The appliance's drop-in `10-go-euc.conf` sorts first and wins (sshd keeps the first value it reads).
- **Internet checks must fail fast.** Sequential probes with long timeouts took about 12 minutes to report "no internet". Probes now run in parallel with a 2-minute deadline.
- **Restarts look like errors.** `go-euc-status` ignores InfluxDB errors in the 2 minutes after a container restart.
- **A redirect to the sign-in says nothing about the service behind it.** nginx answers 302 to `/login` before it reaches the service, so `go-euc-status` checks the sign-in on the web port and the service on its container. A new page behind the sign-in needs both lines.
- **`influx restore` into another org** needs both `--org <old>` and `--new-org <new>`.

## Ports and addresses

- **Keep the address in one place.** The web ports live in `/etc/go-euc/config.env` (`APPLIANCE_HTTP_PORT`, `APPLIANCE_HTTPS_PORT`). Everything that prints or embeds the appliance URL builds it from there, dropping `:443`. That covers first boot, the Telegraf configs, `config.txt`, `go-euc-status`, `go-euc-change-ip` and `go-euc-migrate`. When you add something that shows the address, add it to `go-euc-set-ports` as well. The address *handed to clients* (Telegraf, Proxmox, Grafana's links) comes from one helper, `go-euc-public-url.sh`: host name override, then the Let's Encrypt domain, then the IP. Use it rather than working the address out again.
- **Ports are forwarded one-to-one.** The alternative ports exist for when 80/443 are already taken on the public address, so the router forwards external 8080/4443 to the same ports, and every address, including the Let's Encrypt domain, carries `:4443`. Let's Encrypt still validates on port 80, which can't be changed.
- **When rewriting an address, match whole values.** `192.168.1.13` must not match inside `192.168.1.130`, and a port rewrite of `https://<ip>` must leave `:8086` and `:9443` alone.

## benchmarkle

The landing page's Setup (steps 5 and 6) and Testing sections depend on [GO-EUC/benchmarkle](https://github.com/GO-EUC/benchmarkle), a separate repository that changes on its own schedule. Nothing breaks at build time when it changes: the appliance only finds out when someone runs a test.

- **Check benchmarkle before every major release, and stop if something here needs amending.** List what changed on its `main` since the last appliance release:

  ```bash
  git fetch --tags -q
  since="$(git log -1 --format=%cI "$(git tag -l 'v*' --sort=-v:refname | head -1)")"   # newest release tag (may not be on dev)
  gh api "repos/GO-EUC/benchmarkle/commits?sha=main&since=${since}" --jq '.[] | .sha[0:7] + " " + (.commit.message | split("\n")[0])'
  ```

  Then compare what the appliance relies on (all in `appliance/maintenance/go-euc-benchmarkle.py`):

  | In benchmarkle | The appliance's copy |
  |---|---|
  | `vars.*` and `secrets.*` in `.github/workflows/` | `ENV_VARS`, `ENV_SECRETS`, `AZURE_VARS`, `AWS_VARS`, `GCP_VARS` (`CLOUD_VARS`), and what `setup-environment` writes |
  | `research.yml` inputs (`environment`, `config`, `validate_only`, `analyse`) and its run name, which must contain `(<environment>)` | `cmd_run_research`, `recent_runs`, `cmd_run_progress` |
  | `research.cloud` (`aws`, `gcp`, `nutanix`, or missing = Azure; `Get-ResearchCloud` in `scripts/Benchmarkle.psm1`) | `CLOUDS`, `RESEARCH_CLOUDS`, `cloud_of`, and the readiness check per cloud in `cmd_run_research` |
| Which clouds the configured ref supports: a cloud is offered only when `research/config.<cloud>.schema.json` exists on `BENCHMARKLE_REF` (GCP was on the unmerged `feature/gcp-testing` branch when the appliance learned it) | `cloud_availability` (cached 10 minutes), `available` in `builder-context` |
  | `scripts/azure/Setup.ps1` parameters (`-Name`, `-Repo`, `-Location`) and the variables it writes | `cmd_azure_setup`, `AZURE_VARS` |
  | `scripts/gcp/Setup.ps1` parameters (`-Name`, `-Repo`, `-Region` (also `eu`/`us`/`asia`), `-ProjectId`, `-BillingAccount`; never `-SetInfluxToken`, it prompts), its prerequisites (`gcloud` signed in, read through `CLOUDSDK_CONFIG`; `gh` with `GH_TOKEN`) and the variables it writes (`GCP_PROJECT_ID`, `GCP_WORKLOAD_IDENTITY_PROVIDER`, `GCP_SERVICE_ACCOUNT`, `GCP_STATE_BUCKET`) | `cmd_gcp_setup`, `GCP_VARS` |
| `scripts/aws/Setup.ps1` parameters (`-Name`, `-Repo`, `-Region`, `-ResearchRegions`), its prerequisites (`aws` logged in: `sts get-caller-identity`; `gh` with `GH_TOKEN`) and the variables it writes (`AWS_ROLE_ARN`, `AWS_REGION`, `TF_STATE_BUCKET`, optional `AWS_RESEARCH_REGIONS`) | `cmd_aws_setup`, `AWS_VARS` |
  | `ConvertTo-Slug` (environment names) | `slugify` |
  | Research file fields (`research.title`, `research.description`, `research.cloud`, `scenarios`, `vm_count`, `defaults`) | `research_files` |
  | `research/config.azure.schema.json`, `research/config.aws.schema.json`, `research/config.gcp.schema.json` and `research/config.nutanix.schema.json` (validated against live; `research/config.*.schema.json` are not research files) | `schema_path`, `SCHEMA_FILE_RE`, `schema_errors` / `schemaErrors` in `appliance/web/builder/builder.js` |
  | `docs/<cloud>/test-scenario-catalogue.md` layout (azure, aws, gcp, nutanix): `## The base file` with a JSON block, `## n. Category`, `### n.n Title ✅/⚠️` with an *italic question*, a JSON fragment (`obux`, `aws`, `gcp` and `nutanix` merged per key) and `* ` caveats, and the *Not possible yet* table | `catalogue_path`, `parse_catalogue` |
  | The guides and the schemas as a whole (Ask Claude sends them to Claude as its instructions): `docs/designing-a-research.md`, `docs/framework-limits.md`, and per cloud `docs/<cloud>/README.md`, `test-scenario-catalogue.md`, `framework-limits.md` | `SHARED_DOCS`, `guide_paths` in `go-euc-benchmarkle.py`, `INSTRUCTIONS` in `go-euc-research-claude.py` |
  | Built-in defaults per cloud (`$SettingsDefaults`, `$AwsDefaults`, `$GcpDefaults`, `$NutanixDefaults`, `$ObuxDefaults` in `scripts/Benchmarkle.psm1`), the nested blocks merged per key (`obux`, `aws`, `gcp`, `nutanix`), the AWS root volume, GCP boot disk/zone and Nutanix shape rules (`Test-ScenarioSetting`, `$NutanixVmSizePattern`), the image disk sizes (`disk_size_gb` in `packer/nutanix/<os>/variables.pkr.hcl`), the guide's checklist, the analysis rules (which settings are recorded and so give the summary a focus; since `99041ea` every research compares disk, CPU and memory) and the 300-minute `run` job timeout | `BUILTIN_DEFAULTS`, `NESTED`, `NUTANIX_SIZE_RE`, `NUTANIX_OS`, `effective_scenarios`, `aws_volume_problems`, `gcp_disk_problems`, `nutanix_shape_problems`, and the per-platform tables (`settings`, `unrecorded`, `focus`), `NTX_SIZE`, `JOB_LIMIT_MIN`, `checks()` in `builder.js` |
  | docs/aws/README.md *Before you spend money* (what to check before an AWS run: AMI lookup, instance type offerings, the `L-1216C47A` vCPU quota) and EBS's limits in its troubleshooting table | `aws_check`, `AWS_STANDARD_QUOTA`, `AWS_STANDARD_FAMILY_RE`, `EBS_LIMITS` |
  | docs/gcp/README.md *Before you spend money* (image family lookup, machine types per zone, regional quotas `CPUS` / `<SERIES>_CPUS` / `IN_USE_ADDRESSES` / `SSD_TOTAL_GB`) and the machine series vs boot disk rules in its settings reference | `gcp_check`, `GCP_HYPERDISK_ONLY`, `GCP_PD_ONLY` |
  | vSphere (branch `feature/onprem-vsphere` until merged): `scripts/vsphere/Setup.ps1` parameters (`-Server`, `-Insecure`, `-User`, `-Datacenter`, `-EsxiHost`, `-Datastore`, `-Network`, `-Folder`, `-IsoWs2022/-IsoWs2025/-IsoWin11`, `-StateDir`, `-NonInteractive`, `-Json`, `-Teardown`; `VSPHERE_PASSWORD` and `IMAGE_ADMIN_*` from the environment), the variables it writes, `Test-Environment.ps1 -Json -Config -SkipRunnerChecks -KnownSecret` and its check ids (the Builder leaves out `privileges`, `admin-*`, `state-dir`, `tools`, `tool-*`, `github`), `$VsphereDefaults`, the vSphere rules of `Test-ScenarioSetting` and `Get-VsphereLabel` | `VSPHERE_VARS`, `VSPHERE_SECRETS`, `cmd_vsphere_setup`, `vsphere_check`, `vsphere_problems`, `BUILTIN_DEFAULTS["vsphere"]`, and `VSPHERE`, `vsphereLabels`, `VS_TEMPLATE_GB` in `builder.js` |
  | Proxmox VE: `scripts/proxmox/Setup.ps1` parameters (`-CreateToken`, `-RootUsername`, `-Endpoint`, `-Insecure`, `-Node`, `-Storage`, `-IsoStorage`, `-Bridge`, `-Vlan`, `-IsoWs2022/-IsoWs2025/-IsoWin11`, `-VirtioIso`, `-StateDir`, `-NonInteractive`, `-Json`, `-Teardown`; `PROXMOX_ROOT_PASSWORD` and `IMAGE_ADMIN_*` from the environment), the variables it writes, `Test-Environment.ps1 -Json -Config -KnownSecret` with `PROXMOX_*` from the environment, `$ProxmoxDefaults`, the Proxmox rules of `Test-ScenarioSetting` and `New-ScenarioInput` (linked clone on `PROXMOX_STORAGE`), and `Get-ProxmoxLabel` | `PROXMOX_VARS`, `PROXMOX_SECRETS`, `cmd_proxmox_setup`, `proxmox_check`, `proxmox_problems`, `BUILTIN_DEFAULTS["proxmox"]`, and `PROXMOX`, `PVE_DEFAULTS`, `proxmoxLabels` in `builder.js` |
  | docs/nutanix/framework-limits.md *What passes validation but fails* (cluster and subnet, free memory, storage container, missing image and its ISO) and the `NUTANIX_ISO_WS2022` / `_WS2025` / `_WIN11` / `NUTANIX_VIRTIO_ISO` variables | `nutanix_check`, `NUTANIX_OS` |
  | The `INFLUX_URL`, `INFLUX_ORG` and `OBUX_EMAIL` overrides (README *Your own InfluxDB*) | `setup-environment` |
  | `scripts/nutanix/Setup.ps1`: its parameters (`-Name -Repo -NonInteractive -Json -Endpoint -Port -Insecure -Username -Cluster -Subnet -StorageContainer -IsoWs2022 -IsoWs2025 -IsoWin11 -VirtioIso -StateDir`, `-Teardown`), secrets taken from the environment (`NUTANIX_PASSWORD`, `IMAGE_ADMIN_USERNAME`, `IMAGE_ADMIN_PASSWORD`), its `-Json` check objects (`id, title, status, detail, fix, parameters, value`), that it must run where the runner's tools and `TF_STATE_DIR` are, and the variables it writes | `cmd_nutanix_setup`, `NUTANIX_VARS`, `NUTANIX_SECRETS`, `NTX_STEP_OF` in the landing page |
  | The Prism Central v3 calls of `scripts/nutanix/NutanixApi.psm1` (users/me, clusters/subnets/images list, groups for storage containers, cluster memory and host threads) | `prism`, `prism_list`, `prism_groups`, `cmd_nutanix_discover` |
  | `research.yml`'s input `config_json` (a whole research, wins over `config`), the run title *Research pasted JSON (&lt;environment&gt;)*, and `runs-on` of the job `plan` (self-hosted: every job, *Validate only* too, needs the runner) | `workflow_features`, `dispatch_research`, `check_run` |
  | The runner labels (`self-hosted` + `benchmarkle-<environment>` in `runs-on`) and the tools of the workflows' *Check tooling* steps | `go-euc-runner.sh register`, `appliance/runner/Dockerfile` |
  | `.github/workflows/analysis.yml` (job `runner`: `SELF_HOSTED_RUNNER`) and `ask_appliance` in `analysis/analyze.py` (the request and answer on `GO_EUC_CLAUDE_SOCKET`) | `RUNNER_VARIABLE`, `cmd_analyse` in `go-euc-claude-agent.py`, `go-euc-claude-analysis.socket`, `appliance/runner/Dockerfile` |
  | Nutanix ISO settings (`NUTANIX_ISO_WS2022`, `NUTANIX_ISO_WS2025`, `NUTANIX_ISO_WIN11`: a Prism image name or an http(s) URL) and the Packer plugin's reuse rule for a URL ISO: the image is named after the URL's file name and reused while name **and** URL match (`CreateImageURL` / `sourceImageExists` in packer-plugin-nutanix 1.2.1). The appliance's versioned ISO URLs depend on that rule | `SLOTS` in `go-euc-iso.py`, the `/<version>/<slot>.iso` route in `go-euc-iso-server.py` |

  If anything differs, **don't release**: amend the appliance (and `docs/testing-with-benchmarkle.md`), test it, and only then continue. Quick check: `git grep -hoE '(vars|secrets)\.[A-Z_][A-Z0-9_]*' origin/main -- .github | sort -u` in a benchmarkle clone must list nothing the appliance doesn't create.
- **Never test against a real environment with a real run.** Running `run-research` to check that it *refuses* started a paid research run once, because the environment had become complete in the meantime. Check readiness with `go-euc-benchmarkle status` (`environment.missing`, `azure.missing`, `aws.missing`, `gcp.missing`), and use *Validate only* when a run is really needed.
- **`gcloud auth login --no-launch-browser` works the same way.** It prints an `accounts.google.com` URL, then `Once finished, enter the verification code provided in your browser:`. Same FIFO job (`gcp-login`, `gcp-login-code`). A wrong code goes to Google and fails with `invalid_grant`, which completes nothing.
- **Test another benchmarkle branch without touching the appliance's setting** by loading `go-euc-benchmarkle.py` as a module and pointing `SETTINGS_FILE` at a copy with `BENCHMARKLE_REF=<branch>` (a small root-only harness), rather than editing `/etc/go-euc/benchmarkle.env` on a live appliance.
- **`aws login --remote` waits for a code on standard input.** It prints a sign-in URL, then `Enter the authorization code displayed in your browser:` and reads one line. The appliance runs it as a background job whose standard input is a FIFO the job itself holds open (`start_job(..., stdin_fifo=True)`), and `aws-login-code` writes the pasted code into it. A wrong code fails at once (`Failed to decode the verification code`), so the plumbing can be tested without signing in. Never complete a real sign-in while testing.
- **`go-euc-benchmarkle` reads standard input to the end.** Over a non-interactive SSH session a command without input hangs until stdin closes: give it `</dev/null` (or `echo '{}' |`).
