# GO-EUC Virtual Appliance

This repository builds and publishes the GO-EUC virtual appliance as an OVA (VMware) and a VHD (Hyper-V, Nutanix AHV and other hypervisors). The appliance installs and configures:

- Portainer CE, for managing all of the appliance's containers
- InfluxDB 2.x
- Grafana
- GO-EUC web container (`goeuc/webserver`)
- nginx HTTPS reverse proxy for all of the above
- dashboard provisioning
- downloadable Telegraf Windows client/config bundle over HTTPS
- optional infrastructure collectors for VMware vSphere, Nutanix Prism Element and Proxmox VE (Telegraf containers on the appliance), plus a ready-made Proxmox Metric Server target
- a landing page (`https://<appliance-ip>/`) that ties it all together

## Start here

- **In a hurry?** [docs/tldr.md](docs/tldr.md): setup in six steps, the security essentials and how updates work, on one page.
- **New to the appliance?** Follow [docs/getting-started.md](docs/getting-started.md): requirements, download, import on VMware, Hyper-V, Nutanix or Proxmox, setup, first login, next steps and troubleshooting.
- **Download:** [Releases](https://github.com/GO-EUC/Influx_grafana_deploy/releases), with OVA (VMware) and VHD (Hyper-V, Nutanix AHV, Proxmox VE/KVM) links and checksums in each release.
- **How it fits together:** [docs/architecture.md](docs/architecture.md): ports, request routing, data flow, and what to forward on a router.
- **Windows and VirtIO ISOs for on-prem research:** [docs/iso-downloads.md](docs/iso-downloads.md): where the downloads come from, what the appliance does with them, and how to update a link for a new release.
- **Running GO-EUC research (benchmarkle) from the appliance:** [docs/testing-with-benchmarkle.md](docs/testing-with-benchmarkle.md): your GitHub environment, Azure, AWS and Google Cloud setup and research runs, from the landing page's Setup and Testing sections.
- **Reaching it from the internet:** [docs/external-access.md](docs/external-access.md): the GO-EUC tunnel for GO-EUC members (`https://<first name>.go-euc.com`, no public IP needed), or DNS and port forwarding (direct, through a reverse proxy you already run, or on the alternative ports 8080/4443), Let's Encrypt.
- **Security:** [docs/security.md](docs/security.md): what is exposed, what the appliance holds and what an attacker could do with it, how to keep that small (only Google, with 2-step verification, for everything opened from outside, signing out of the clouds, a read-only Prism Central account), and what to do if the appliance is compromised.
- **S3 storage:** [docs/s3-storage.md](docs/s3-storage.md): the appliance's S3 endpoint (Garage), connecting to it, buckets and keys, and what isn't backed up.
- **Something not working?** Run `sudo go-euc-status` on the appliance; see [Troubleshooting](docs/getting-started.md#8-troubleshooting).
- **Keeping it current:** [docs/updates.md](docs/updates.md): scheduled updates, the update banner and *Update appliance*, which installs a newer release in place.
- **Moving to a fresh appliance instead?** Follow [docs/switching-appliances.md](docs/switching-appliances.md): deploy the new appliance, run `sudo go-euc-migrate <old-ip>` on it, switch clients over, switch the old one off.
- **What changed:** [CHANGELOG.md](CHANGELOG.md). **Building, releasing and testing the appliance:** [docs/development.md](docs/development.md), and [lessons.md](lessons.md) for pitfalls found along the way. Releases are created on demand from the workflow; see [Releasing](docs/development.md#releasing).

The rest of this README is the reference for each feature.

## What the appliance contains

The appliance is built from Ubuntu Noble cloud image and includes:

- build-time injected assets:
  - `scripts/step1_install_base.sh`
  - `Dashboards.zip`
  - `Telegraf/*`
  - first-boot and maintenance services under `appliance/firstboot/` and `appliance/maintenance/`
  - infrastructure collector Telegraf configs under `appliance/collectors/` (installed at `/opt/go-euc-installer/collectors/`)
- first-boot automation:
  - `go-euc-firstboot.service` (main provisioning orchestrator)
  - `go-euc-autogrow.service` (disk/filesystem growth fallback)
  - `go-euc-ensure-ssh.service` (SSH availability safety net)
  - `go-euc-webfiles.service` (API backend behind nginx: reached by nginx only through the Unix socket `/opt/influx-grafana/run/api.sock`; also `127.0.0.1:18080` for local use on the appliance)
- maintenance tools in `/usr/local/bin`:
  - `go-euc-appliance-update.sh` (full update), `go-euc-update-schedule.py` (scheduled full updates), `go-euc-release.py` (appliance releases: check and install in place), `go-euc-upgrade.sh` (older container-only refresh)
  - `go-euc-collector.sh` (infrastructure collectors)
  - `go-euc-publish-telegraf-config.sh` (renders the Telegraf downloads)
  - `go-euc-local-access.sh` (local-subnet allow-list for `config.txt`)
  - `go-euc-letsencrypt-deploy-hook.sh` (applies renewed certificates to nginx)
  - `go-euc-grafana-dashboards.py` (wraps bare Grafana v2 dashboard exports so file provisioning accepts them)
  - `go-euc-status` (one-command health check and troubleshooting pointers)
  - `go-euc-migrate` (copy all data and hand-made dashboards from an old appliance, over the network)
  - `go-euc-change-ip` (change the IP address after setup: a static one, e.g. to take over an old appliance's address, or `dhcp`)
  - `go-euc-address-changed.sh` (run by `networkd-dispatcher` when the address changes, e.g. a new DHCP lease: refreshes the `config.txt` subnet list, the Telegraf downloads and the console banner)
  - `go-euc-set-ports` (web server on the standard ports 80/443 or the alternative 8080/4443)
  - `go-euc-set-hostname` (public host name clients are given, with or without a Let's Encrypt certificate)
  - `go-euc-benchmarkle` (the Setup and Testing sections' backend: GitHub environment, Azure, AWS and Google Cloud setup, research runs) and `go-euc-install-test-tools.sh` (PowerShell, Azure CLI, AWS CLI, Google Cloud CLI, GitHub CLI)
  - `go-euc-backup.sh` / `go-euc-restore.sh` (file-based backup and restore)
- credential and status output (all root-only, mode 600):
  - `/opt/influx-grafana/credentials.env`
  - `/opt/influx-grafana/appliance-login.env`
  - `/opt/influx-grafana/install-summary.txt` (`sudo cat` this for every login and token)
  - `/etc/go-euc/break-glass.env`
  - `/var/log/go-euc-install.log`
- `/etc/issue` status banner (`INITIALIZING`, `COMPLETE`, `FAILED`), with the appliance's address (live) and its generated `goeucadmin` password

## Installation and first-boot flow

1. Deploy the generated image in your hypervisor: the OVA for VMware, or the VHD for Hyper-V or Nutanix AHV. For AHV, use Prism → Image Configuration → Upload Image → From URL with the VHD link, then create a VM with a disk cloned from the image. Minimum 2 vCPU / 4 GB RAM; use 4 vCPU / 8 GB if collectors will run.
2. Boot the VM. Nothing to answer: the appliance asks DHCP for an address and sets itself up.
   - It generates a `goeucadmin` password (three groups of four, e.g. `k7mp-x3qa-9fz2`, kept in `/etc/go-euc/config.env`) and shows it on the VM console's login screen, with the address. That password is the login for the web page, SSH and the console.
   - The host name becomes `goeuc-<end of the MAC address>`.
3. First-boot provisioning runs automatically:
   - network/host setup (DHCP; a static address later under *Setup → Network* on the web page, or `go-euc-change-ip`)
   - Docker install
   - Portainer + InfluxDB + Grafana deployment
   - Influx buckets creation (`Performance`, `Tests`, `Proxmox`) and write-only tokens (Telegraf → `Performance`, Proxmox Metric Server → `Proxmox`)
   - datasource and dashboards provisioning
4. Completion details are written to the console once and to `/opt/influx-grafana/install-summary.txt`.

## Credentials and access

- `goeucadmin`: appliance console/SSH login (sudo) and the web login: the sign-in page (`/login`) for the landing page and `/api/` (scripts can send it as HTTP basic auth), and HTTP basic auth for `/telegraf/` (`/config.txt` is local-subnet only, no login). The web login is stored separately as a hash, so if you later change the OS password, update the web login too (prompts for the new password):

  ```bash
  sudo sh -c 'printf "goeucadmin:%s\n" "$(openssl passwd -6)" > /opt/influx-grafana/nginx/auth/htpasswd'
  ```
- Break-glass account (`recovery`): a random password is generated per VM on first boot. It is shown on the local console banner only while setup is pending, running or failed; afterwards it is in `/etc/go-euc/break-glass.env`.
- Portainer, InfluxDB and Grafana admin passwords are random per VM and stored in the root-only files above. They are not published over HTTP.
- Infrastructure collector settings (including vCenter/Prism Element passwords and the Proxmox token secret) are kept root-only in `/etc/go-euc/collector-<type>.env` and `/etc/go-euc/telegraf-<type>.env`.
- `https://<appliance-ip>/config.txt` (`/opt/influx-grafana/public/config.txt`) is the appliance's full configuration and credential record: service endpoints plus every login (appliance, break-glass, Portainer, InfluxDB, Grafana), the InfluxDB admin token, the Telegraf write-only token and the Proxmox Metric Server settings and token. It is served **without a login, but only to clients on the appliance's local IPv4 subnet(s)**; requests from anywhere else get `403 Forbidden`.
  - The allow-list is generated by `go-euc-local-access.sh` from the appliance's own interface addresses (Docker networks excluded) into `/opt/influx-grafana/nginx/auth/local-subnets.conf`. First boot and **Run Full Appliance Update** refresh it; after changing the appliance IP manually, run `sudo go-euc-local-access.sh`. To allow more networks (for example a management LAN routed to the appliance), list them in `/etc/go-euc/config.env` as `APPLIANCE_EXTRA_LOCAL_SUBNETS='10.20.0.0/24'` (space- or comma-separated) and run `sudo go-euc-local-access.sh`; they are kept on every refresh. Anyone on those networks can read every appliance password without a login.
  - Requests that reach the appliance over IPv6 are always refused, because Docker's proxy hides their real source address.
  - The file itself is mode 640 (root and the nginx container only). On the appliance: `sudo cat /opt/influx-grafana/public/config.txt`, or `curl http://127.0.0.1:18080/config.txt`.
- Telegraf clients get a write-only token scoped to the `Performance` bucket, not the InfluxDB admin token.
- SSH password login (for `goeucadmin` and the break-glass account) is enabled once first boot has given `goeucadmin` its own password (generated, or from `config.env`). A drop-in, `/etc/ssh/sshd_config.d/10-go-euc.conf`, overrides the Ubuntu cloud image's `60-cloudimg-settings.conf`, which disables password login.

Optional: you can pre-seed or manually edit `/etc/go-euc/config.env` using `appliance/firstboot/config.env.example`.

## Unattended deployment (cloud-init)

Without any input the appliance uses DHCP and generates its password. To set them yourself (a static address, your own password, a host name), write `/etc/go-euc/config.env` with the hypervisor's cloud-init data: the image runs cloud-init, which finishes before first boot starts. Example user-data:

```yaml
#cloud-config
users:
  - name: goeucadmin
    shell: /bin/bash
    groups: [sudo]
    lock_passwd: false
    ssh_authorized_keys: ["ssh-ed25519 AAAA... you@example"]   # optional
write_files:
  - path: /etc/go-euc/config.env
    permissions: "0600"
    content: |
      APPLIANCE_NAME=goeuc-appliance
      # Leave out the next four lines for DHCP (or set APPLIANCE_NET_MODE=dhcp)
      APPLIANCE_NET_MODE=static
      APPLIANCE_STATIC_IP_CIDR=192.168.10.50/24
      APPLIANCE_GATEWAY=192.168.10.1
      APPLIANCE_DNS=192.168.10.1
      APPLIANCE_LOGIN_PASSWORD='<new goeucadmin password>'   # leave out to have one generated (shown on the console)
```

On Nutanix AHV, pass this as the VM's guest customization (cloud-init); on VMware, use a cloud-init datasource such as guestinfo. `testing/nutanix/deploy.py` deploys to AHV this way. Cloud-init data can stay readable on the VM (for example on AHV's config drive), so change the password afterwards if that matters in your environment.

## Service endpoints after provisioning

- Appliance landing page: `https://<appliance-ip>/`
- Portainer: `https://<appliance-ip>/portainer/`
- InfluxDB UI and API: `https://<appliance-ip>/influx/` (the web UI with its own InfluxDB login), and `https://<appliance-ip>:8086/` for tools that want InfluxDB at the root of a host:port.
- InfluxDB API for clients: `https://<appliance-ip>/influx`. nginx strips the `/influx` prefix; this is the URL in the Telegraf downloads and the Proxmox Metric Server "API Path Prefix".
- Grafana: `https://<appliance-ip>/grafana/`
- GO-EUC Web: `https://<appliance-ip>/goeucweb/`
- S3 storage (Garage): `https://<appliance-ip>:3900` for S3 clients, `https://<appliance-ip>/files/` to browse the files, `https://<appliance-ip>/ui/` for buckets and keys; see [docs/s3-storage.md](docs/s3-storage.md).
- Portainer direct access remains available: `https://<appliance-ip>:9443`. Portainer is the tool for managing the appliance's containers, including the collectors.
- InfluxDB API at the root, for tools that take a host and port instead of a URL (OBUX, InfluxDB client libraries): `https://<appliance-ip>/api/v2/...` (token required).
- The InfluxDB container isn't published on the host (nginx serves `:8086` with TLS), and Grafana (`3000`) is bound to localhost; use the HTTPS addresses above.
- **Web ports:** the addresses above use the standard ports 80/443. With the alternative ports they become `https://<appliance-ip>:4443/...` (HTTP on 8080). Switch on the landing page (*Setup → 2 Web ports*), with `sudo go-euc-set-ports standard|alternative`, or before first boot with `APPLIANCE_HTTP_PORT` / `APPLIANCE_HTTPS_PORT` in `config.env` or cloud-init. The Telegraf downloads, `config.txt`, the Proxmox Metric Server settings and Grafana's links follow the change; Windows machines already running Telegraf need the new config. 8086, 9443 and 22 don't change. From the internet, forward external 8080 and 4443 to the same ports on the appliance; see [docs/external-access.md](docs/external-access.md#setup-3-the-alternative-ports-8080--4443-when-80-and-443-are-already-in-use).

## Landing page

`https://<appliance-ip>/` (login: `goeucadmin`) ties the appliance together in one page, in the GO-EUC website's look (logo and favicon from `appliance/web/assets/`; the Inter font loads from Google Fonts when the browser has internet access, with a system font otherwise):

- **Services**: Grafana, InfluxDB, Portainer, GO-EUC Web and `config.txt`
- **Setup**: the steps after deploying, in order: **1 Public host name** (the name clients are given), **2 Web ports** (standard 80/443 or alternative 8080/4443), **3 Certificates** (Let's Encrypt setup and renew), **4 Claude** (*Ask Claude* on your GO-EUC Claude Team seat, and Claude Code on your computer connected over MCP) and **5 GitHub access** with your benchmarkle environment (see [docs/testing-with-benchmarkle.md](docs/testing-with-benchmarkle.md)). *Continue with Google* for GO-EUC members is always on, and from outside the internal networks only Google gets in (see [docs/security.md](docs/security.md#google-sign-in))
- **Cloud Providers**: Azure, AWS and Google Cloud sign-in and their `Setup.ps1`, side by side (Google Cloud switches on once benchmarkle's configured branch supports it)
- **On-Prem Providers**: the installation ISOs (Windows and the Nutanix VirtIO drivers) for research on Nutanix CE, served to Prism Central by the appliance's ISO server
- **Testing**: run a research (Azure, AWS, Google Cloud, Nutanix CE or VMware vSphere), recent runs, the Research Builder and your research pull requests
- **On-Prem Providers**, Monitoring: the collectors for VMware vSphere, Nutanix Prism Element and Proxmox VE, inside each hypervisor's card (see [Infrastructure collectors](#infrastructure-collectors-vsphere-nutanix-proxmox-ve))
- **Telegraf for Windows**: downloads, the install guide, and **Fetch latest Telegraf package**
- **Maintenance**: **Run Full Appliance Update**
- **Activity**: the output of every action on the page, in a panel on the right

Every section, and every Setup step, folds away by clicking its heading (keyboard: Enter or Space); a folded step keeps its status badge in view. The Activity panel folds to a slim strip that still shows how many actions are running. The page remembers what you folded (per browser, `localStorage`), and a link to a folded section opens it.

## Telegraf download over appliance web UI (HTTPS)

Dockerized nginx serves `/opt/influx-grafana/public/` behind the `goeucadmin` login (HTTP basic auth for `/telegraf/`), including:

- `/telegraf/telegraf-*_windows_amd64.zip` (latest Telegraf Windows x64 package)
- `/telegraf/telegraf_windows_amd64_latest.zip` (stable filename pointer to latest package)
- `/telegraf/telegraf.exe` (extracted from the downloaded zip for direct download)
- `/telegraf/telegraf.conf`
- `/telegraf/telegraf_vsphere.conf`
- `/telegraf/telegraf_nutanix.conf`
- `/telegraf/telegraf_proxmox.conf`
- `/telegraf/WINDOWS_INSTALL.md` (Windows deployment instructions)
- `/telegraf/WINDOWS_INSTALL.html` (browser-friendly rendered view of the instructions)

`/config.txt` is the exception to the login: it needs no password but is restricted to the appliance's local subnet (see [Credentials and access](#credentials-and-access)).

`telegraf.conf` files are rendered by `go-euc-publish-telegraf-config.sh` with:

- Influx org
- Influx URL (`https://<appliance-ip>/influx`, or `https://<domain>/influx` once Let's Encrypt is active)
- write-only Influx token for the `Performance` bucket
- `insecure_skip_verify` (`true` with the self-signed certificate, `false` with Let's Encrypt)

**Fetch latest Telegraf package** (`POST /api/refresh-telegraf`) downloads the latest Telegraf Windows x64 release into `/telegraf/`.

## Updates and maintenance

**Run Full Appliance Update** (`POST /api/full-update`) performs:

- Ubuntu package update/upgrade on the VM
- migration of legacy compose files to include nginx reverse proxy + GO-EUC web services when missing
- the container update: each container to the newest image of its line, a restore point first, and a rollback for a container that doesn't come back healthy (see below)
- dashboard bundle refresh from the dashboard URL baked in at build time (`/etc/go-euc/dashboard-url`, overridable with `DASHBOARDS_ZIP_URL` in `config.env`)
- Telegraf package/executable refresh and config re-publish in `/telegraf/`
- re-run of the local-subnet allow-list for `config.txt`

Container images follow a line (`appliance/images.json`): the newest release within a version the appliance is made for, so security fixes arrive without an appliance release. *Maintenance → Containers* shows them and updates them; a restore point is made first, and a container that doesn't come back healthy is rolled back (image and data).

| Container | Follows |
|-----------|---------|
| InfluxDB | `influxdb:2-alpine` (newest 2.x: the appliance relies on InfluxDB 2) |
| Grafana | newest `grafana/grafana:13.x` |
| nginx | `nginx:alpine` |
| Portainer | `portainer/portainer-ce:lts` |
| GO-EUC Web, Cloudflare tunnel | `latest` |
| Telegraf (collectors) | newest `telegraf:1.x-alpine` |

A new major version (InfluxDB 3, Grafana 14, Telegraf 2) comes with an appliance release, which moves the line. **Backups** (*Maintenance → Backups*): restore points (data and container versions, made before every update and release), exports for a new appliance, and the files a release replaced; each can be downloaded, restored or deleted there, and a backup can be uploaded. See [docs/updates.md](docs/updates.md#backups).

**Scheduled updates** (*Maintenance → Scheduled updates*) run the full appliance update in a daily, weekly or monthly window and restart when an OS update needs it; they replace the older optional daily container refresh (`AUTO_UPGRADE_ENABLED=true` / `go-euc-upgrade.timer`). **New appliance releases** install in place with *Update appliance* (a banner says when one is available, or when benchmarkle supports something the appliance doesn't). **Security scan** (*Maintenance → Security scan*) checks the running containers' images for known vulnerabilities with Trivy, daily and on demand, and shows the findings there and in Activity. See [docs/updates.md](docs/updates.md).

**Status:** `sudo go-euc-status` shows setup state, network and internet access, services, containers, collectors, the health of every web address, recent errors, and where each log is. The console banner points to it.

**Moving to a new appliance:** instead of *Update appliance*, you can deploy a fresh appliance and move your data. On the new appliance, `sudo go-euc-migrate <old-ip>` reads the old appliance's InfluxDB token from its `config.txt` (or asks for it). It copies every bucket over the InfluxDB API into the new appliance's own buckets and org, keeping the new tokens, plus dashboards made by hand in the old Grafana. The old appliance is only read. `sudo go-euc-change-ip <ip/prefix>` moves the new appliance onto the old address afterwards. Full guide: [docs/switching-appliances.md](docs/switching-appliances.md).

**File-based backup:** *Export for a new appliance* in *Maintenance → Backups*, or `sudo go-euc-backup.sh`, exports every InfluxDB bucket (as line protocol), the collector settings, the carry-over settings and Grafana's database into one root-only archive. It's standalone, so it also runs when copied onto older appliances. `sudo go-euc-restore.sh <archive> [--with-grafana]` writes the data into the new appliance's own buckets and org, keeping its tokens. It then starts the restored collectors and, with `--with-grafana`, restores Grafana's database and resets its admin password to the new appliance's. Download the export in *Backups* and upload it on the new appliance (or use SSH/`scp`), then *Import* it; for switching appliances over the network, `go-euc-migrate` is simpler.

**First-boot internet check:** before installing anything, first boot checks that the Ubuntu mirrors and Docker are reachable. If not, it stops with `FAILED: No internet access …` on the console, naming the unreachable sites. Fix the network and reboot to resume. Required and optional sites: [Requirements](docs/getting-started.md#2-requirements).

The landing page's *Setup → 3 Certificates* step has the **Let's Encrypt Setup** form (`POST /api/configure-letsencrypt`) and **Renew Let's Encrypt Certificate** (`POST /api/renew-letsencrypt`). See [TLS certificates](#tls-certificates).

## Infrastructure collectors (vSphere, Nutanix, Proxmox VE)

The appliance can collect hypervisor metrics itself, so no Windows machine is needed for infrastructure monitoring. Each collector is a Telegraf container (newest `telegraf:1.x-alpine`, see the container lines above) on the appliance's Docker network. Each writes to the `Performance` bucket using the Telegraf write-only token.

They live in the hypervisor cards under **On-Prem Providers** on `https://<appliance-ip>/`: each card (Nutanix CE, VMware vSphere, Proxmox VE) has a **Monitoring** part with the collector's status and its settings. Setting up Nutanix CE or VMware vSphere for research starts the collector with the setup account (for Nutanix on the cluster's Prism Element address, read from Prism Central), and setting up Proxmox VE starts it with a read-only token the setup makes, unless it is already on. To monitor without benchmarkle, or with another account, open *Monitoring settings* and click **Save and Start**.

- Before starting, the appliance checks the target:
  - **vSphere**: vCenter is reachable with valid TLS
  - **Nutanix**: the Prism Element API accepts the credentials
  - **Proxmox**: node discovery works with the token

  An unreachable address or bad TLS fails within seconds, and the container isn't started. Starting then takes about a minute: the appliance waits for the first collection and shows the container log in the **Activity** panel, so a rejected login or other collection error is reported straight away.
- **Stop** removes the container but keeps the settings. Each card shows the current status.
- Leave the password blank to keep the saved one when changing other settings.
- **Verify the … TLS certificate**: leave unticked for systems with self-signed certificates.

| Collector | Container | Source | Measurements | Collection |
|-----------|-----------|--------|--------------|------------|
| VMware vSphere | `telegraf-vsphere` | vCenter (`inputs.vsphere`), address normalised to `https://<host>/sdk` | Telegraf vSphere plugin measurements (`vsphere_vm_*`, `vsphere_host_*`, ...) | VM and host (realtime) every 20 s; cluster, datastore and datacenter (historical) every 5 min |
| Nutanix Prism Element | `telegraf-nutanix` | Prism Element v2.0 API `GET /api/nutanix/v2.0/hosts/` (`inputs.http` + `json_v2`), port 9440 by default | `nutanix_host`: one series per host (`host`, `host_uuid`, `hypervisor_ip` tags) with CPU, memory, IOPS, bandwidth, latency, network and storage capacity, plus derived `*_pct` / `*_Bps` fields | every 5 s |
| Proxmox VE | `telegraf-proxmox` | Proxmox API with an API token, port 8006 by default | `proxmox` (per VM/LXC, from `inputs.proxmox`), `proxmox_node` (node status: CPU, iowait, load, memory, swap, rootfs, KSM, CPU info), `proxmox_node_rrd` (1-minute node history incl. network throughput, ZFS ARC, pressure stalls), `proxmox_resource` (every node, VM, LXC and storage in the cluster), `proxmox_cluster` (membership and quorum) | 10 s; history 60 s; quorum 30 s |

**Common hypervisor measurement.** Every collector also writes each host to `hypervisor_host`, with the same tags and fields on every platform, so vSphere, Nutanix and Proxmox VE hosts can be compared directly (the **Hypervisor Performance Realtime** dashboard and the *Hypervisor* rows of *Analyzing* and *Comparing New* use it):

| Field | Unit | vSphere | Nutanix | Proxmox VE |
|---|---|---|---|---|
| `cpu_usage_pct`, `memory_usage_pct` | % | host totals | host | node |
| `memory_used_bytes`, `memory_total_bytes` | bytes | consumed, capacity | used, capacity | node |
| `net_rx_Bps`, `net_tx_Bps` | bytes/s | host total | host | sum of the node's VMs and containers |
| `storage_read_Bps`, `storage_write_Bps` | bytes/s | host total | controller (CVM) view | sum of the node's VMs and containers |
| `storage_iops` | IO/s | host total | controller | not available |
| `storage_latency_ms` | ms | highest device latency | controller average | not available |

Tags: `platform` (`vsphere`, `nutanix`, `proxmox`) and `host` (ESXi host, Nutanix host or Proxmox node name). Hosts report every 20 s (vSphere), 5 s (Nutanix) or 10 s (Proxmox VE). The platform-specific measurements in the table above are unchanged.

Notes per collector:

- **vSphere**: a read-only vCenter account is enough.
- **Nutanix Prism Element**: the form asks for the **Prism Element** address: the cluster's virtual IP or name, **not Prism Central**. The v2.0 hosts API is served by each cluster's Prism Element. A read-only Prism Element account (Viewer role) is enough.
- **Proxmox VE**: the username/password fields are the API token ID (`user@realm!tokenname`) and secret. Nodes are discovered through the API when the collector starts, and the config gets one section per node. Save again (or run a full update) after adding nodes. Create a read-only token on any node:

  ```bash
  pveum user add telegraf@pve
  pveum acl modify / -role PVEAuditor -user telegraf@pve
  pveum user token add telegraf@pve monitoring -privsep 1
  pveum acl modify / -role PVEAuditor -token 'telegraf@pve!monitoring'
  ```

### Proxmox VE Metric Server (push)

Proxmox can also push its own built-in metrics directly to the appliance's InfluxDB, alongside the collector. These go to the separate `Proxmox` bucket with their own write-only token: Proxmox's measurement names (`system`, `cpustat`, `memory`, ...) would otherwise clash with the Windows Telegraf data in `Performance`.

The Proxmox card's **Also push Proxmox's own metrics** panel shows the exact values and a ready-to-run command, also recorded in `config.txt` under `ProxmoxMetricServer`. In Proxmox: Datacenter → Metric Server → Add → InfluxDB:

- Server: the appliance address, Port: `443` (`4443` with the alternative web ports), Protocol: `HTTPS`
- Organization: the Influx org, Bucket: `Proxmox`, Token: the Proxmox write-only token
- Advanced: API Path Prefix `/influx`, Verify Certificate off while the appliance uses its self-signed certificate

```bash
pvesh create /cluster/metrics/server/goeuc --type influxdb --server <appliance> --port 443 \
  --influxdbproto https --api-path-prefix /influx --organization <org> --bucket Proxmox \
  --token <proxmox-token> --verify-certificate 0
```

### How the collectors work

- Settings, including passwords and token secrets, are kept root-only in `/etc/go-euc/collector-<type>.env`. They are passed to the container through a root-only Docker env-file, `/etc/go-euc/telegraf-<type>.env`.
- The Telegraf configs in `appliance/collectors/` (installed at `/opt/go-euc-installer/collectors/`) hold no secrets. The Proxmox config is rendered per cluster into `/opt/influx-grafana/collectors/telegraf-proxmox.conf`.
- The collectors appear in **Portainer** like every other container, so their logs and state can be viewed and they can be stopped or restarted there. Changes made to a collector container in Portainer are replaced the next time it is started from the landing page or refreshed by an update.
- The daily upgrade timer and **Run Full Appliance Update** refresh every enabled collector (`go-euc-collector.sh all apply-enabled`).
- API endpoints (behind the same basic auth): `GET /api/collectors/<type>/status`, `POST /api/collectors/<type>/configure`, `POST /api/collectors/<type>/disable`, and `GET /api/proxmox-metric-server`.

From the appliance shell (`<type>` is `vsphere`, `nutanix` or `proxmox`):

```bash
sudo go-euc-collector.sh <type> status     # settings (no password), container state, recent log
sudo go-euc-collector.sh <type> apply      # recreate from saved settings (re-discovers Proxmox nodes)
sudo go-euc-collector.sh <type> disable    # stop and remove the container
```

Windows alternatives: `telegraf_vsphere.conf`, `telegraf_nutanix.conf` and `telegraf_proxmox.conf` from `/telegraf/` run the same collection on a Windows machine (see `Telegraf/WINDOWS_INSTALL.md`).

## GO-EUC tunnel (Cloudflare)

GO-EUC members can reach their appliance from anywhere at `https://<first name>.go-euc.com`, without a public IP, port forwarding, DNS name or certificate. *Setup → Access → GO-EUC tunnel → Set up with Google* sets it up; *Remove* deletes it. Details: [docs/external-access.md](docs/external-access.md).

**How traffic flows.** The appliance only connects outwards. Cloudflare terminates TLS for the name and forwards requests through the tunnel to nginx's tunnel-only port, where every request counts as external.

```mermaid
flowchart LR
    user["Browser or<br/>Telegraf client"] -- "HTTPS<br/>name.go-euc.com" --> edge["Cloudflare edge<br/>(go-euc.com zone)"]
    subgraph appliance["GO-EUC appliance (lab network)"]
        cfd["cloudflared<br/>goeuc-cloudflared"] -- "HTTPS :8443<br/>(tunnel only)" --> nginx["nginx<br/>goeuc-nginx"]
        nginx --> apps["Landing page, Grafana,<br/>InfluxDB /influx/, Portainer,<br/>/telegraf/"]
    end
    cfd -- "outbound 7844<br/>TCP/UDP" --> edge
```

**What *Set up with Google* does.** The sign-in relay (`auth.go-euc.com`, a Cloudflare Worker in `cloudflare/auth-relay`) holds GO-EUC's Cloudflare API token and creates the tunnel. The connector token goes straight from the relay to the appliance, never through the browser, and the relay keeps no state.

```mermaid
sequenceDiagram
    autonumber
    actor M as GO-EUC member
    participant A as Appliance
    participant R as Relay (auth.go-euc.com)
    participant G as Google
    participant C as Cloudflare API
    M->>A: Set up with Google
    A->>A: new secret, claim = SHA-256(secret)
    A->>R: redirect with the claim
    R->>G: sign in (go-euc.com accounts only)
    G-->>R: name and address
    R-->>M: confirm: name, appliance address, moves your tunnel?
    M->>R: Set up (a connected tunnel only moves with its token)
    R-->>A: signed note (member, claim, confirmed name), via the browser
    A->>R: note + secret + current token (server to server)
    R->>R: check signature, SHA-256(secret) = claim, tunnel not live elsewhere
    R->>C: create tunnel, route to nginx :8443
    R->>C: DNS name.go-euc.com, remove the member's old tunnel
    R-->>A: host name + connector token
    A->>A: start cloudflared, set public host name
```

**Who gets in.**

| Through the tunnel | Access |
|---|---|
| Landing page, `/api/`, Research Builder, Grafana, Portainer, GO-EUC Web | *Continue with Google* by the tunnel's owner (default), the GO-EUC members they list, or every GO-EUC member (a choice on the card); the password works only on the local network |
| InfluxDB API (`/influx`, `/api/v2/`) | InfluxDB token |
| InfluxDB web UI (`/influx/`) | *Continue with Google* as above, then InfluxDB's own login |
| `/telegraf/` | a signed-in browser, or the appliance password (Windows machines); at most 30 requests a minute per visitor |
| `/config.txt` | never |

The tunnel's address becomes the appliance's [public host name](#public-host-name), so the Telegraf configs and Grafana's links use it. Each member has one tunnel: setting it up on another appliance moves the name there, after a confirmation on GO-EUC's relay page; a tunnel that's connected only moves after *Remove* on the appliance running it. Needs outbound port **7844** (TCP and UDP) to Cloudflare and **443** to `auth.go-euc.com`.

## TLS certificates

The nginx front end always serves HTTPS and starts with a generated self-signed certificate.

Optional Let's Encrypt automation is enabled when both values are set in `/etc/go-euc/config.env`:

- `APPLIANCE_LETSENCRYPT_DOMAIN=appliance.example.com`
- `APPLIANCE_LETSENCRYPT_EMAIL=admin@example.com`

When configured:

- first-boot attempts automatic certificate issuance
- `certbot.timer` renews automatically; a deploy hook (`go-euc-letsencrypt-deploy-hook.sh`) copies renewed certificates into nginx, reloads it and re-publishes the Telegraf configs
- cert renewal is also available from the web UI button
- Grafana's own URL becomes `https://<domain>/grafana/`, so the links Grafana generates (share links, alert notifications) use the domain instead of `http://localhost/grafana/` (`go-euc-grafana-url.sh`, called by the deploy hook)
- on the alternative web ports these addresses keep the port (`https://<domain>:4443/`); Let's Encrypt still validates on port 80, see [docs/external-access.md](docs/external-access.md#setup-3-the-alternative-ports-8080--4443-when-80-and-443-are-already-in-use)
- the active nginx certificate switches from self-signed to Let's Encrypt

### Public host name

The address the appliance gives to clients, in the Telegraf downloads, the Proxmox Metric Server settings and the links Grafana generates (share links, alert notifications), is chosen in this order (`go-euc-public-url.sh`):

1. the **public host name** you set: *Setup → 1 Public host name* on the landing page, `sudo go-euc-set-hostname <name>[:<port>]` (`--clear` to remove it), or `APPLIANCE_PUBLIC_HOSTNAME` in `config.env` / cloud-init. Use it when a DNS name or a reverse proxy points at the appliance, with or without a certificate;
2. the **Let's Encrypt domain**, once its certificate is active;
3. the appliance's **IP address** (Grafana keeps its default `http://localhost/grafana/` in this case).

The port is the appliance's web port, left out when it's 443; a host name can carry its own (`goeuc.example.com:443` for a proxy publishing an appliance that listens on 4443). Telegraf verifies TLS only when the name is covered by the appliance's own Let's Encrypt certificate. The setting only changes the addresses handed out; nginx answers on any name.

Let's Encrypt validates over port 80 from the internet. DNS, port forwarding and reverse-proxy setups are covered in [docs/external-access.md](docs/external-access.md).

For Windows install steps, see `Telegraf/WINDOWS_INSTALL.md`.
