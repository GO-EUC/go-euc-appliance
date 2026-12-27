# Getting started with the GO-EUC appliance

This guide takes you from nothing to a working appliance, assuming you have never used it before. The [README](../README.md) is the reference for every feature.

## 1. What the appliance is

The GO-EUC appliance is a ready-made Ubuntu virtual machine that collects and shows performance data for EUC (end-user computing) testing. You import it into your hypervisor and answer a few questions on its console. It then sets itself up with:

- **InfluxDB**, the database that stores the metrics
- **Grafana**, with the GO-EUC dashboards preloaded
- **Telegraf** packages and ready-made configs for the Windows machines you test
- optional **infrastructure collectors**: the appliance itself gathers VMware vSphere, Nutanix Prism Element or Proxmox VE metrics
- **Portainer**, for managing the appliance's containers
- a **landing page** at `https://<appliance-ip>/` that ties it all together: Services first, then **Setup** (numbered steps: public host name, web ports, certificates, Claude, GitHub access and your benchmarkle environment, cloud providers), **Testing**, the collectors, Telegraf and Maintenance. Click a section's heading (or a Setup step's) to fold it once it's done; the page remembers it, and the Activity panel on the right folds to a strip

## 2. Requirements

**Virtual machine**

| | Minimum | Recommended (with collectors) |
|---|---|---|
| vCPU | 2 | 4 |
| Memory | 4 GB | 8 GB |
| Disk | 100 GB thin-provisioned (included in the image; grows automatically if you enlarge it) | |
| Boot | Legacy BIOS (tested). The image also has an EFI partition, but UEFI boot hasn't been tested yet. | |

**Network**
- **DHCP** on the network, or a free **static IPv4 address** plus the subnet's gateway and a DNS server. The appliance asks DHCP for an address as soon as it boots; *Setup → Network* on the web page switches to a static address. Without DHCP, set the static address with cloud-init ([Unattended deployment](../README.md#unattended-deployment-cloud-init)). With DHCP, a **reservation** for the VM's MAC address keeps the address the same (the appliance identifies itself to DHCP by its MAC address).
- **Internet access** during first boot and for updates. There is no proxy support. Outbound access needed:

  | To | Port | Why |
  |---|---|---|
  | `archive.ubuntu.com`, `security.ubuntu.com` | 80 | Ubuntu packages |
  | `download.docker.com` | 443 | Docker installation |
  | `registry-1.docker.io`, `auth.docker.io`, `production.cloudflare.docker.com` | 443 | container images |
  | `api.github.com`, `github.com` | 443 | finding the latest Telegraf version (optional) |
  | `dl.influxdata.com` | 443 | Telegraf for Windows package download (optional) |
  | `goeucartifacts4hiu9i.blob.core.windows.net` | 443 | dashboard updates (optional) |
  | `acme-v02.api.letsencrypt.org` | 443 | Let's Encrypt certificates (optional) |
  | `region1.v2.argotunnel.com`, `region2.v2.argotunnel.com` (port 7844, TCP and UDP), `auth.go-euc.com` | 7844 / 443 | the GO-EUC tunnel, for GO-EUC members (optional) |
  | `packages.microsoft.com`, `cli.github.com`, `awscli.amazonaws.com`, `packages.cloud.google.com` | 443 | PowerShell, Azure CLI, GitHub CLI, AWS CLI and Google Cloud CLI for benchmarkle testing (optional: setup continues without them) |

  First boot checks the required sites before installing anything. If they aren't reachable, setup stops with a clear message instead of failing halfway (see [Troubleshooting](#8-troubleshooting)).

- **Inbound** to the appliance, from your admin machine and the machines being tested:

  | Port | Used for |
  |---|---|
  | 443 | Landing page, Grafana, Portainer, GO-EUC Web, and the InfluxDB API that Telegraf writes to (4443 with the alternative web ports) |
  | 8086 | InfluxDB web UI and API (HTTPS) |
  | 80 | Redirects to HTTPS. For Let's Encrypt it must be reachable **from the internet** (HTTP validation). 8080 with the alternative web ports. |
  | 3900 | [S3 storage](s3-storage.md) (optional) |
  | 9443 | Portainer direct (optional) |
  | 8090 | Windows installation ISOs for Prism Central (plain HTTP, local network only; only if you test on Nutanix CE) |
  | 22 | SSH for administration (optional) |

- **Outbound to monitored systems**, only if you use the collectors: vCenter on 443, Prism Element on 9440, Proxmox VE on 8006.

## 3. Download

Open the [Releases page](https://github.com/GO-EUC/Influx_grafana_deploy/releases). Each release lists download links for:

- `go-euc-appliance-<build>.ova`, for VMware
- `go-euc-appliance-<build>.vhd`, for Hyper-V, Nutanix AHV, Proxmox VE and other KVM hypervisors
- a `.sha256` file for each

To check a download, compare its hash with the first value in the matching `.sha256` file:

```bash
shasum -a 256 go-euc-appliance-<build>.vhd                     # macOS / Linux
Get-FileHash go-euc-appliance-<build>.vhd -Algorithm SHA256    # Windows PowerShell
```

## 4. Import the appliance

Use the steps for your hypervisor. Only the Nutanix AHV steps have been tested end to end so far; the others are standard imports, marked *not yet tested*.

**Nutanix AHV (tested)**
1. Prism Element → Settings → Image Configuration → Upload Image. Choose **From URL**, paste the `.vhd` link, and set the type to *Disk*.
2. Create a VM: 4 vCPU and 8 GB RAM (or 2 / 4), **Legacy BIOS**. Add a disk cloned from the image, and a NIC on the network where the appliance will live.
3. Power it on and open the VM console.

**VMware vSphere / ESXi (not yet tested)**
1. vSphere Client → Deploy OVF Template, and select the `.ova`. Choose thin provisioning and the right network.
   The VM gets a VMXNET3 network card and a VMware Paravirtual SCSI controller (hardware version 14, ESXi 6.7 or later).
2. Adjust CPU and memory if needed, power on, and open the console.

**Microsoft Hyper-V (not yet tested)**
1. Create a **Generation 1** VM (Generation 2 VMs can't use `.vhd` files) with 4 GB+ RAM, connected to the right virtual switch.
2. Choose "Use an existing virtual hard disk" and select the `.vhd`.
3. Set the processor count, start the VM, and connect to its console.

**Proxmox VE / other KVM (not yet tested)**
1. Copy the `.vhd` to the Proxmox host, then create the VM, import the disk, attach it and make it the boot disk. Replace `9000` with a free VM ID and `local-lvm` / `vmbr0` with your storage and bridge:
   ```bash
   qm create 9000 --name go-euc --memory 8192 --cores 4 --net0 virtio,bridge=vmbr0 --scsihw virtio-scsi-single
   qm importdisk 9000 go-euc-appliance-<build>.vhd local-lvm
   qm set 9000 --scsi0 local-lvm:vm-9000-disk-0 --boot order=scsi0
   qm start 9000
   ```
2. Open the VM's console in the Proxmox web interface.

## 5. First boot

Nothing to answer: the appliance gets an address from DHCP and sets itself up.

1. Open the VM's console. Within a minute or two the login screen shows **`GO-EUC APPLIANCE - INITIALIZING`**, with:
   - the **appliance login**: `goeucadmin` and a password generated for this appliance (three groups of four, e.g. `k7mp-x3qa-9fz2`). It's your login for the web page, SSH and the console, so write it down.
   - its **address** under *Current network*, from DHCP.
2. It sets itself up; the login screen then shows `COMPLETE`. That usually takes under 10 minutes; it depends mostly on your internet connection.
3. For a **static address**, use *Setup → Network* on the web page once it's up (or `sudo go-euc-change-ip <ip/prefix>` on the console). Without DHCP on the network, set it with cloud-init (below).

To deploy many appliances, or skip the console entirely, see [Unattended deployment](../README.md#unattended-deployment-cloud-init).

## 6. First login

1. Browse to **`https://<appliance-ip>/`** (the address on the console's login screen). Your browser will warn that the connection isn't private. That's expected: the appliance starts with a *self-signed* certificate. Continue anyway (*Advanced → Proceed* or similar). You can replace it with a trusted Let's Encrypt certificate later; see [Let's Encrypt](#7-next-steps).
2. Sign in as **`goeucadmin`** with the password from the console's login screen.
3. Find the logins for the individual services. Each appliance gets its own random passwords, in one of two places:
   - **Services → config.txt** on the landing page. It opens from a computer on the **same subnet** as the appliance; elsewhere it's refused, which is deliberate.
   - On the appliance console or over SSH: `sudo cat /opt/influx-grafana/install-summary.txt`.

   | Service | Address | Username |
   |---|---|---|
   | Grafana | `https://<ip>/grafana/` | `admin` |
   | InfluxDB | `https://<ip>/influx/` | `influxadmin` |
   | Portainer | `https://<ip>/portainer/` | `admin` |

## 7. Next steps

**Collect data from the machines you test (Windows)**
Download Telegraf and its config from **Telegraf for Windows** on the landing page, and follow [WINDOWS_INSTALL.md](../Telegraf/WINDOWS_INSTALL.md). The configs are already filled in with this appliance's address and a write-only token, and the data appears in the `Performance` bucket.

**Look at the dashboards**
In Grafana, open *Dashboards*. Seven GO-EUC dashboards are preloaded. What they need:

| Dashboards | Data they need |
|---|---|
| Windows Performance Realtime, Windows Process Realtime | Telegraf data from the Windows machines (`Performance` bucket). They work as soon as data arrives. |
| Hypervisor Performance Realtime | A hypervisor collector (vSphere, Nutanix or Proxmox VE, on its On-Prem Providers card). Hosts from every platform side by side, from the common `hypervisor_host` measurement. *Analyzing* and *Comparing New* have a *Hypervisor* row with the same metrics per test run (pick the hosts with *Hypervisor host*). |

**Picking hosts.** The pickers of *Analyzing* and *Comparing New* run in this order: which test (*Tests*, *Runs*), where it ran (*Platform*, *Hypervisor host*, *Windows machine*), what to plot (*Measurement*, *Field*, *Instance*), and *Interval*. The *Measurement* / *Field* panels use the host picker that fits the measurement: `hypervisor_host`, `vsphere_*`, `nutanix_host` and `proxmox*` follow *Hypervisor host* (each selected host is its own line, e.g. `run 01 · esx01`; for `proxmox_resource` only the node's own row), everything else follows *Windows machine*. To compare hypervisors, pick `hypervisor_host`: it has the same fields and units on vSphere, Nutanix and Proxmox VE; the others are one platform's own detail.
| Windows Process Analysis, Windows Process Test Runs | Telegraf data plus test-run records in the `Tests` bucket, written by the GO-EUC test tooling. |
| Analyzing, Comparing New | Telegraf data, test runs in `Tests`, and OBUX benchmark results in an **`OBUX`** bucket. |

The appliance creates the `Performance` and `Tests` buckets, but **not `OBUX`**. If you use the OBUX benchmark, create it once in the InfluxDB UI (`https://<ip>:8086/` → *Load Data* → *Buckets* → *Create Bucket*, name `OBUX`), then point the benchmark's InfluxDB output at the appliance.
**InfluxDB organisation.** The appliance's InfluxDB organisation is `monitoring`. If your test tooling expects a different organisation (the GO-EUC lab uses `GO`), set it **before first boot**, because it can't be changed afterwards: put `INFLUX_ADMIN_ORG=GO` in `/etc/go-euc/config.env` with the [cloud-init data](../README.md#unattended-deployment-cloud-init). The same works for the other overrides in `appliance/firstboot/config.env.example`.

**Collect hypervisor metrics (optional)**
Under **On-Prem Providers** on the landing page, each hypervisor card has a **Monitoring** part: setting up Nutanix CE or VMware vSphere for research starts it, or open *Monitoring settings*, fill them in and click *Save and Start* (also for Proxmox VE). See [Infrastructure collectors](../README.md#infrastructure-collectors-vsphere-nutanix-proxmox-ve).

**Internal networks (optional)**
*Setup → Internal networks* shows the appliance's own network and lets you trust more private networks (a management LAN, your VPN). Trusted networks can read `/config.txt` without a login and keep the appliance login when Google sign-in is on.

**Trusted certificate and access from the internet (optional)**
If the appliance has a public DNS name and port 80 is reachable from the internet, use **Setup → 3 Certificates** on the landing page. Renewals are automatic. [External access](external-access.md) explains the DNS record and port forwarding: straight to the appliance, through a reverse proxy you already run, or on the alternative ports.

**Web ports (optional)**
If ports 80/443 are taken, switch the appliance to 8080/4443 under **Setup → 2 Web ports** (or `sudo go-euc-set-ports alternative`). The landing page then lives at `https://<appliance-ip>:4443/`.

**Keep it up to date**
Use **Maintenance → Run Full Appliance Update** now and then. It updates Ubuntu, the containers, the dashboards and Telegraf.

## 8. Troubleshooting

Start with **`sudo go-euc-status`** on the appliance console or over SSH. It checks setup, network, services, containers, collectors and every web address, and tells you where to look next. The console banner also shows the setup state.

| Symptom | What to do |
|---|---|
| Banner says `FAILED: No internet access` | The appliance couldn't reach the sites in [Requirements](#2-requirements); the banner lists which. Fix the firewall or network (no proxy support) and reboot, and setup carries on automatically. If you mistyped the IP, gateway or DNS in the wizard, log in and run `sudo go-euc-console-wizard.sh` to enter them again; it reboots and setup resumes. |
| Banner says `FAILED` with another reason | Run `sudo go-euc-status` and `sudo tail -100 /var/log/go-euc-install.log`. During setup, the banner also shows the **break-glass** account (`recovery`) for logging in if `goeucadmin` doesn't work. |
| Web page doesn't load | Check the VM has the IP you expect (`ip a` on the console) and that port 443 is reachable from your PC. If the web ports were switched to the alternative ones, the page is at `https://<ip>:4443/`; `sudo go-euc-set-ports standard` switches back. |
| Browser certificate warning | Expected with the default self-signed certificate (see [First login](#6-first-login)). |
| Forgot the `goeucadmin` password | From a computer on the appliance's subnet, open `https://<ip>/config.txt`. It lists the appliance login and the break-glass account. |
| A collector shows an error | The card's message and the Activity panel show the reason. Also try `sudo go-euc-collector.sh <vsphere\|nutanix\|proxmox> status`. |
| Portainer shows "timed out" | Restart it with `sudo docker restart portainer`. Current releases create the Portainer admin automatically during setup. |

Logs: first boot `sudo journalctl -u go-euc-firstboot.service`, installer `/var/log/go-euc-install.log`, full update `/var/log/go-euc-appliance-update.log`, containers `sudo docker logs <name>`.

## 9. Moving from an older appliance

New releases are installed by deploying a new appliance and copying your data across with one command on the new appliance:

```bash
sudo go-euc-migrate <old-appliance-ip>
```

The old appliance is only read, so you can switch back until you delete it. The full step-by-step guide, including keeping the same IP address, is [switching-appliances.md](switching-appliances.md).
