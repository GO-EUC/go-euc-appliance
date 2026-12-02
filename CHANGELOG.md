# Changelog

## Unreleased

### Added
- **On-Prem Providers**, a new section of the landing page (after Cloud Providers, before Testing) for research on your own hypervisor, starting with **Installation ISOs**. Its *Installation ISOs* card downloads Microsoft's evaluation ISOs (Windows Server 2022, Windows Server 2025, Windows 11 Enterprise, en-US) straight to the appliance, paste a link to any ISO, or upload one from the browser (16 MB chunks, resumable). Each is checked (ISO 9660, SHA-256) and stored as `windows_server_2022.iso`, `windows_server_2025.iso` or `windows_11.iso`; the previous file stays in use until its replacement is complete. **Updates:** the appliance asks each ISO's source once a day (HEAD only) whether a newer file exists, and *Update* / *Update all* fetch it; the Microsoft links come from `appliance/iso/catalogue.json` on `main`, so a new Windows release needs no appliance update. A fourth slot takes the **Nutanix VirtIO drivers** (`nutanix_virtio.iso`): *Download from Nutanix* fetches the public VirtIO ISO (1.2.5) from `download.nutanix.com`, with a fold-out on finding a newer version's link (My Nutanix, Community Edition, the download thread). Backend `go-euc-iso` (`/api/iso/...`); downloads resume after an interruption.
- **ISO server** (`go-euc-iso-server`, port 8090): serves those ISOs to Prism Central over plain HTTP outside nginx and its login, read-only, to private addresses only, as an unprivileged sandboxed service. Every ISO has a versioned URL (`/<sha256 prefix>/<file>`) so Prism Central fetches an updated file instead of reusing the old image.
- **Activity tabs:** *All*, *Running* and *Complete*, with counts, so finished actions can be looked at apart from what's still going on (remembered per browser; the tabs stay usable while an action runs).
- **Self-hosted runner image** for benchmarkle's on-prem jobs (`go-euc-runner.sh`, not wired to the page yet): PowerShell, Terraform, Packer, ansible-core < 2.21 with WinRM/NTLM, FreeRDP 3, Xvfb and xorriso, unprivileged and without sudo; the runner agent lives in `/var/lib/go-euc/runner` and the Terraform state in `/var/lib/go-euc/tfstate`.

### Changed
- **Cloud Providers** is its own section of the landing page (it was Setup step 6), between Setup and On-Prem Providers, with its own nav link. Azure, AWS and Google Cloud are cards side by side that each fold by their heading; Setup now ends at step 5. Messages that pointed to *Setup > Azure/AWS/Google Cloud* now say *Cloud Providers > ...*.

### Fixed
- **Activity: Clear is remembered.** Finished `Setup.ps1` jobs no longer come back in the Activity panel after a reload once you've cleared them (per browser); a job that finishes later still shows. Job status now includes when the job finished.

## v4.0 (2026-12-01)

### Added
- **AWS for benchmarkle research.** benchmarkle runs a research on Azure or on AWS EC2 (`"cloud": "aws"` in the research file). The appliance supports both: **Setup → AWS** signs in with `aws login --remote` (open the link on any device, paste the authorization code back on the page; the sign-in stays root-only in `/var/lib/go-euc/aws`) and runs benchmarkle's `scripts/aws/Setup.ps1` (S3 state bucket, GitHub OIDC provider, IAM role, and the environment's `AWS_ROLE_ARN`, `AWS_REGION`, `TF_STATE_BUCKET`, optional `AWS_RESEARCH_REGIONS`). The AWS CLI v2 is installed from AWS's official installer during first boot and updated on every full update. New commands/endpoints: `aws-login`, `aws-login-code`, `aws-cancel`, `aws-regions`, `aws-setup`, and `cloud-check` (`azure-check` stays as an alias).
- **Run readiness per cloud:** a real run needs the shared environment settings plus the variables of the research's cloud; `status` reports Azure and AWS separately, and the research list shows each research's cloud.
- **Research Builder for Azure, AWS and Google Cloud:** pick the cloud on the Start step (or in the Question step); each cloud has its own fixed settings (AWS: AMI owner and name filter, root volume type, IOPS and throughput; GCP: image project, family or pinned image, zone, boot disk type, IOPS and throughput), marked recorded or not recorded in InfluxDB, its own rules from benchmarkle's guides (AWS volume rules, EBS limits, Graviton and Server Core images fail; GCP boot disk and zone rules, Arm64 machine types fail, machine series vs disk type), *Check AWS* / *Check GCP*, Ask Claude per cloud and guide links per cloud. Existing drafts stay Azure.
- **Research Builder backend for every cloud:** `builder-context` returns per cloud the schema (`research/config.<cloud>.schema.json`), the catalogue (`docs/<cloud>/test-scenario-catalogue.md`, `obux`, `aws` and `gcp` merged per key), the built-in defaults, the docs, the signed-in account, the regions and the readiness. The submit checks use the research's own schema and rules (AWS root volume: io1/io2 need IOPS, none with gp2, throughput only with gp3). The read-only **AWS check** resolves the AMI filter (newest match, architecture), checks the instance types are offered (vCPUs, memory), the On-Demand Standard vCPU quota for the largest scenario, and the root volume against EBS's limits and the instance's EBS baseline. **Ask Claude** gets the shared guides plus the cloud's README, catalogue, limits and schema.
- **Landing page reorganised:** Services, then **Setup** with numbered steps in the order an appliance is set up (1 Public host name, 2 Web ports, 3 Certificates, 4 Anthropic API key, 5 GitHub access with your environment, 6 Cloud providers: Azure, AWS and Google Cloud side by side), then **Testing** (run a research, full width), Infrastructure collectors, Telegraf and Maintenance. Public host name and Web ports moved out of Maintenance, Certificates out of its own section.
- **Folding:** every section and every Setup step folds by clicking its heading (keyboard too); a folded step keeps its status badge. The Activity panel folds to a slim strip that shows how many actions are running. Remembered per browser.
- **Google Cloud for benchmarkle research** (`"cloud": "gcp"`), the same way as AWS: **Setup → Google Cloud** signs in with `gcloud auth login --no-launch-browser` (open the link on any device, paste the verification code back on the page; root-only in `/var/lib/go-euc/gcloud`) and runs benchmarkle's `scripts/gcp/Setup.ps1` (project, state bucket, workload identity, service account, and the environment's `GCP_PROJECT_ID`, `GCP_WORKLOAD_IDENTITY_PROVIDER`, `GCP_SERVICE_ACCOUNT`, `GCP_STATE_BUCKET`). The Google Cloud CLI is installed from Google's signed apt repository. New commands/endpoints: `gcp-login`, `gcp-login-code`, `gcp-cancel`, `gcp-regions`, `gcp-setup`; `cloud-check` and `claude-research` handle `gcp` (image, machine types per zone, CPU/IP/disk quotas, boot disk vs machine series; boot disk and zone rules in the submit checks).
- **Google Cloud billing help:** the Google Cloud card lists the open billing accounts of the signed-in Google account (`gcp-billing`, read-only) to pick the one a new project is linked to, with a *Need a billing account?* fold-out: a link to create one in the Cloud Console, the *Billing Account User* role for a shared one, then Refresh and run `Setup.ps1` again. It opens by itself when `Setup.ps1` stops on billing.
- **Clouds follow benchmarkle:** a cloud is offered only when benchmarkle's configured branch has its schema (`available` in `builder-context` and `status`), so a cloud benchmarkle hasn't released yet shows as *not in benchmarkle yet* and switches on by itself once it has, without an appliance update.
- **Documentation links per cloud:** each cloud card (Azure, AWS, Google Cloud) links to its own benchmarkle guide and its Setup, Settings and Troubleshooting sections, on the branch the appliance reads.

### Changed
- Follows benchmarkle's move to per-cloud files: `scripts/azure/Setup.ps1`, `research/config.azure.schema.json`, `docs/azure/test-scenario-catalogue.md`, and the schema files are no longer listed as research.

## v3.0 (2026-11-28)

### Added
- **Web ports:** the web server (nginx) can use the standard ports 80/443 or the alternative 8080/4443. Switch on the landing page (*Maintenance → Web ports*), with `sudo go-euc-set-ports standard|alternative`, or before first boot with `APPLIANCE_HTTP_PORT` / `APPLIANCE_HTTPS_PORT`. The Telegraf configs, `config.txt` (new `HTTPPort` / `HTTPSPort` entries), the install summary and the Proxmox Metric Server settings follow the change, and `go-euc-status`, `go-euc-change-ip` and `go-euc-migrate` (`<old-ip>:<port>`) know about it.
- **InfluxDB API at the root** of the web port (`https://<appliance>/api/v2/...`, token required), for tools that take a host and port instead of a URL, such as OBUX and the InfluxDB client libraries.
- **Testing section (GO-EUC/benchmarkle)** on the landing page: save an Anthropic API key (credentials and `config.txt`) and a GitHub token (root-only); **set up your environment** in the benchmarkle repository (InfluxDB `OBUX` bucket and a read/write token for Tests, Performance and OBUX; secrets `INFLUXDB_TOKEN`, `ANTHROPIC_API_KEY`; variables `INFLUX_URL`, `INFLUX_ORG`, `OBUX_EMAIL`); **Azure** device sign-in and benchmarkle's `Setup.ps1`; **run a research** (validate only by default) and see recent runs. Backend `go-euc-benchmarkle`; PowerShell 7, Azure CLI and GitHub CLI are installed during first boot and updated by the full update. See `docs/testing-with-benchmarkle.md`.
- **Research Builder** (*Testing → Design a research…*): a guided pop-out that turns a question into a benchmarkle research file, based on benchmarkle's guides: catalogue templates read live from the repository, fixed settings, what varies, scenarios (baseline first), sample size and time budget, a live checklist, and a read-only Azure check (images, VM sizes, quota, ephemeral disk fit). With an Anthropic API key saved, **Ask Claude** designs the research from a description, using benchmarkle's guides (Claude Opus 5.5; the Anthropic Python SDK is installed in `/opt/go-euc/python`). It submits the file as a branch and pull request, validates it on the branch, and tracks the pull request until a maintainer has approved and merged it. Needs the GitHub token's **Contents** and **Pull requests** permissions with write access.
- **Activity panel** on the right edge of the landing page (below it on narrow screens): every action with a timer, live output for the full update and the Telegraf refresh, the Azure sign-in and `Setup.ps1` output, and research runs job by job.
- **Extra networks for `config.txt`:** `APPLIANCE_EXTRA_LOCAL_SUBNETS` in `/etc/go-euc/config.env` adds networks (for example a management LAN) to the `config.txt` allow-list, kept on every refresh.
- **GO-EUC branding on the landing page:** the go-euc.com look (dark theme, lime accent, Inter, GO-EUC logo and favicon). Same sections and functions as before.
- **Public host name** (*Maintenance → Public host name*, `sudo go-euc-set-hostname <name>[:<port>]`, or `APPLIANCE_PUBLIC_HOSTNAME`): the name clients are given in the Telegraf downloads, the Proxmox Metric Server settings and Grafana's links, with or without a Let's Encrypt certificate, e.g. behind a reverse proxy.
- **Grafana links use the Let's Encrypt domain.** Once a certificate is active, Grafana's own URL becomes `https://<domain>/grafana/` (with `:4443` on the alternative ports), so share links and alert notifications no longer point at `http://localhost/grafana/` (`go-euc-grafana-url.sh`, run by the certificate's deploy hook and kept by the installer).
- **[External access guide](docs/external-access.md):** DNS, port forwarding straight to the appliance, through a reverse proxy (one public IP shared with other services), or on the alternative ports; what's exposed; Let's Encrypt troubleshooting. The architecture page shows the three setups.

## v2.0 (2026-11-25)

Major release. Existing appliances move to it by deploying a new appliance and running `sudo go-euc-migrate <old-ip>` on it (see `docs/switching-appliances.md`).

### Security
- **Command injection fixed.** Anyone who could reach the appliance could run commands as root through the Let's Encrypt email field. Email and domain validation is now strict, and every value written to `/etc/go-euc/config.env` (wizard, web API) is shell-quoted.
- **Login required** (the `goeucadmin` appliance login, HTTP basic auth) for the landing page, `/telegraf/` and `/api/`.
- **`config.txt`** still lists every credential, but nginx serves it without a login only to the appliance's local IPv4 subnet(s); everyone else gets 403. The file is mode 640 (root and the nginx container). The subnet list is generated by `go-euc-local-access.sh`.
- **Break-glass password**: random per build and rotated per VM on first boot. It's shown on the console banner only while setup is pending or has failed. The console wizard now requires a new `goeucadmin` password (8+ characters, not the default).
- **SSH password authentication** is only enabled after the wizard has replaced the default password.
- **Write-only InfluxDB tokens**: Telegraf clients and collectors get a token that can only write to `Performance`; Proxmox Metric Server gets one that can only write to `Proxmox`. The admin token is no longer distributed.
- **Fewer open ports**: InfluxDB (8086) and Grafana (3000) are bound to localhost and reached through nginx; Portainer's edge port 8000 is no longer published.
- **Secrets and files**: secrets come from a cryptographically secure source. The install log and credential files are root-only (600), and the full credential summary is no longer appended to `/etc/issue`.
- **Pinned container images**: Grafana `13.3`, Portainer `2.45.4`, `goeuc/webserver:2004.01`, Telegraf `1.40`; InfluxDB `2.7` and nginx `1.27-alpine` as before.

### Fixes
- **`/telegraf/` returned 403 Forbidden** after signing in in the first v2.0 build: nginx had no directory listing for the folder, so the landing page's *Browse /telegraf/* link and the Windows install guide led nowhere (individual files still downloaded). `/telegraf/` now shows a file listing behind the same login. v2.0 was re-released with this fix.
- **Telegraf configs** didn't parse: the `token` line was missing its closing quote, and the `TELEGRAG` placeholder was misspelled.
- **Telegraf TLS**: configs set `insecure_skip_verify = true` while the appliance uses its self-signed certificate. Once Let's Encrypt is active, they switch to the domain with full verification (`go-euc-publish-telegraf-config.sh`).
- **Long-running actions**: nginx no longer times out `/api/` calls after 60 s, and the API server handles requests in parallel.
- **InfluxDB uploads**: nginx accepts write batches up to 32 MB on `/influx/` (Proxmox Metric Server sends up to 25 MB).
- **Full update** no longer re-runs the whole installer every time; the compose detection pattern was wrong.
- **Let's Encrypt renewals** from `certbot.timer` are now applied to nginx by a deploy hook.
- **Dashboards**: `Dashboards.zip` no longer includes `__MACOSX` files, and extraction skips them.
- **CI** publishes `Dashboards.zip` to the Azure `files` container on `main` and bakes its URL into each image, so appliance updates match the repo.

#### Found by the first end-to-end test on Nutanix AHV (`testing/`)
- **InfluxDB API through `/influx` didn't work.** InfluxDB 2.7 has no base-path setting (`INFLUXD_HTTP_BASE_PATH` was silently ignored), so every `/influx/...` request reached its web UI and got a 200 HTML page. This broke Telegraf clients (`https://<ip>/influx`), the collectors and the Proxmox Metric Server push without any visible error; the install health check was fooled the same way. nginx now strips the `/influx` prefix for the API. InfluxDB's UI and API are served over TLS on `https://<ip>:8086/`, and the container is no longer published on the host. Collectors write to `http://influxdb:8086` directly, and the installer checks health with `influx ping`.
- **Every `/api/*` call returned 502**, so no landing-page button or form worked. nginx tried to reach the API backend on the Docker gateway while it only listened on `127.0.0.1`. nginx now uses a Unix socket shared only with its container (mode 660, nginx group), so the backend still never listens on the network.
- **`/portainer/` returned 404.** Portainer's `--base-url` only changes generated links, so nginx now strips the prefix, and it adds WebSocket headers for container consoles.
- **Collector configs failed under Telegraf 1.38+ strict environment handling**, which only substitutes variables inside quoted strings and inserts them raw. Collector env files now carry raw values (TOML-escaping them added stray backslashes to passwords). TLS verification is written into each config when the collector starts.
- **One dashboard was never provisioned.** `GO-EUC-Windows-Process-Analysis.json` was a bare Grafana v2 spec, which file provisioning rejects. `go-euc-grafana-dashboards.py` wraps such exports into full `dashboard.grafana.app/v2` resources when the bundle is extracted.
- **An unreachable vCenter looked healthy.** The vSphere plugin only connects on its first collection, after the startup check. Collectors now run a pre-flight check before starting (vCenter reachability and TLS; Prism Element login), so wrong addresses fail in seconds.
- **Troubleshooting dashboard** (previously only in the published bundle) is now in the repo's `Dashboards.zip`, with its data source resolved to `DS_GO` (its `${DS_DS_GO}` placeholder had left its panels without a data source). Extracted dashboards are made readable for Grafana whatever permissions the zip records.
- **Duplicate dashboard title**: the Test Runs dashboard was titled "GO-EUC: Windows Process Analysis"; it's now "GO-EUC: Windows Process Test Runs".

- **Portainer admin never created.** Portainer 2.45 requires a one-time setup token for the first admin, so the installer's request was rejected (403) and Portainer locked itself after 5 minutes ("timed out"). The installer now reads the token from Portainer's log, checks for an existing admin, retries after a restart if needed, and no longer passes the password on the command line.
- **`config.env` service overrides were ignored** (`INFLUX_ADMIN_ORG`, the admin users/passwords): first boot never passed them to the installer. They're now exported.
- **SSH password login never worked**, although first boot tried to enable it: the Ubuntu cloud image's `sshd_config.d/60-cloudimg-settings.conf` (`PasswordAuthentication no`) takes precedence over `sshd_config`. A `10-go-euc.conf` drop-in now enables it after the wizard. Appliances from earlier releases only accept SSH keys.
- **First-boot internet check took ~12 minutes to give up** with an unreachable DNS server (sequential 10 s probes). It now probes in parallel with a 2-minute deadline and shows "Waiting for internet access (attempt N)" on the banner. The banner also shows the configured DNS servers instead of the local stub `127.0.0.53`.
- **`go-euc-status` flagged collectors after updates and reboots**: it counted the brief write errors while InfluxDB restarts, which Telegraf retries without data loss. Those are now ignored.
- **Packages installed before the static IP was applied.** First boot installed packages before configuring the network, so on networks without DHCP those installs failed silently. The network is now configured first.

### Features
- **Infrastructure collectors**: Telegraf containers on the appliance, each configured from its own landing-page card, managed by `go-euc-collector.sh`, and refreshed by updates:
  - **VMware vSphere**: realtime VM/host metrics every 20 s, historical cluster/datastore/datacenter every 5 min.
  - **Nutanix Prism Element**: `nutanix_host` from the Prism Element v2.0 hosts API, one series per host (the original Windows config only recorded the first host).
  - **Proxmox VE**: discovers every node through the API. Collects per-VM/LXC stats (`inputs.proxmox`), node status, 1-minute node history (network throughput, ZFS ARC, pressure stalls), every cluster resource including storage, and quorum.
- **Proxmox Metric Server target**: a `Proxmox` bucket and write-only token. The Proxmox card shows the settings and a ready-made `pvesh` command.
- **Landing page** reorganised into Services, Infrastructure collectors, Telegraf for Windows, Maintenance, Certificates and an Activity panel.
- **Windows Telegraf templates** for Nutanix Prism Element and Proxmox VE, alongside the vSphere one.
- **Unattended deployment**: cloud-init can pre-seed the console wizard's answers (see README, "Unattended deployment").
- **First-boot internet check**: stops with a clear `FAILED: No internet access` banner, naming the unreachable sites, instead of failing partway through.
- **`go-euc-status`**: one command for setup state, network, services, containers, collectors, endpoint health, recent errors and log locations.
- **`go-euc-migrate <old-ip>`**: switch to a new appliance with one command on the new appliance. It copies every InfluxDB bucket over the API (into the new org, keeping the new tokens) and hand-made Grafana dashboards; the old appliance is only read. Guide: `docs/switching-appliances.md`.
- **`go-euc-change-ip`**: change the static IP after setup (e.g. take over the old appliance's address); refreshes the `config.txt` subnet list, the Telegraf downloads and the banner.
- **`go-euc-backup.sh` / `go-euc-restore.sh`**: file-based backup and restore of InfluxDB data, collector settings, carry-over settings and optionally Grafana's database.
- **Releases on demand**: pushes to `main` no longer create a release automatically. Run the build workflow on `main` with **Create release** and choose a **major** or **minor** version. The release lists that build's OVA/VHD links with SHA-256 checksums, links to the guides and changelog at that version, and the generated change list.
- **End-to-end test suite** in `testing/`: unattended Nutanix AHV deployment plus on-box, HTTP, collector, wizard and maintenance checks.

### Documentation
- `docs/getting-started.md` corrected:
  - **Telegraf downloads:** they come from `dl.influxdata.com`; GitHub is only used for the version lookup.
  - **Let's Encrypt:** needs inbound port 80 from the internet and outbound access to `acme-v02.api.letsencrypt.org`.
  - **Dashboards:** now listed by the data they need (`Tests`, and an `OBUX` bucket the appliance doesn't create).
  - **Hyper-V:** Generation 1 because Gen 2 can't use `.vhd`.
  - **Proxmox:** exact import commands.
  - **Setup:** wait for the `PENDING-CONSOLE-CONFIG` screen before logging in, and realistic setup times.
  - **Troubleshooting:** re-running the wizard to fix network settings.
- New `docs/switching-appliances.md`: switching from an old to a new appliance (what moves, checklist, steps, same-IP variant, rollback, troubleshooting).
- New `docs/getting-started.md` for first-time users: requirements (including internet and ports), download, import per hypervisor, setup wizard, first login and the certificate warning, where each password is, next steps, troubleshooting, and moving from an older appliance.
- New `docs/development.md` (build, CI/release, Terraform, testing), moved out of the README. The README now opens with a "Start here" section.
- GitHub Release notes link to the getting-started guide.
- README: credentials and access, landing page, updates and image pins, infrastructure collectors, Proxmox Metric Server, unattended deployment, testing, and the actual release flow (images in Azure Blob, links in GitHub Releases).
- `Telegraf/WINDOWS_INSTALL.md`: HTTPS downloads with the appliance login, write-only token, TLS behaviour, and the Nutanix and Proxmox templates.
- `terraform/README.md`: both blob containers and what uses them.
- `appliance/firstboot/config.env.example`: quoting rules, no default passwords, dashboard URL override.
