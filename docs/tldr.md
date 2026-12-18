# GO-EUC Appliance: the short version

One virtual machine with InfluxDB, Grafana, Telegraf downloads, a landing page that ties them together, and everything needed to run GO-EUC research with benchmarkle on Azure, AWS, Google Cloud, Nutanix CE, VMware vSphere or Proxmox VE.

## Set it up

1. **Deploy** the OVA (VMware) or VHD (Hyper-V, Nutanix, Proxmox) from [Releases](https://github.com/GO-EUC/go-euc-appliance/releases). → [Getting started](getting-started.md#4-import-the-appliance)
2. **Power it on:** it gets an address from DHCP and sets itself up in about 10 minutes. The VM console shows the address and the generated `goeucadmin` password. → [First boot](getting-started.md#5-first-boot)
3. **Open `https://<appliance>/`** and log in as `goeucadmin`. → [First login](getting-started.md#6-first-login)
4. **Work through *Setup* 1-6:** public host name, web ports, certificate, Anthropic key, GitHub access (your environment and the self-hosted runner), Google sign-in.
5. **Connect where research runs:** *Cloud Providers* (Azure, AWS, Google Cloud) and/or *On-Prem Providers* (installation ISOs, Nutanix CE, VMware vSphere, Proxmox VE). → [Testing with benchmarkle](testing-with-benchmarkle.md)
6. **Run or design a research** under *Testing* (the Research Builder helps). → [Research Builder](testing-with-benchmarkle.md#research-builder)

Reaching it from the internet (for cloud research VMs, Let's Encrypt, Grafana from outside)? → [External access](external-access.md)

## Keep it safe

- **Switch on *From outside, only Google*** (*Setup → 6 Google sign-in*) as soon as the appliance is reachable from outside: everything people open from outside then needs *Continue with Google* by a GO-EUC member (go-euc.com) and its 2-step verification; the password works only on the internal networks (*Setup → Internal networks*). GO-EUC members can sign in with Google out of the box; switch that off there if only your own people should.
- **Forward only 80 and 443.** Never SSH, InfluxDB's UI or Portainer.
- **Your local network is trusted:** `/config.txt` there holds every appliance password, with no login. It is never served through a reverse proxy.
- **Store little:** sign the appliance out of each cloud after its setup, give the Builder read-only hypervisor accounts, and give the GitHub token an expiry date.
- **If it is ever compromised:** follow the checklist.

→ [Security](security.md), including the [compromise checklist](security.md#if-the-appliance-is-compromised)

## Keep it current

- **Scheduled updates** (*Maintenance*): OS, containers, dashboards and Telegraf in a window you pick (daily, weekly or monthly), restarting only when an OS update needs it.
- **Security scan** (*Maintenance*): a daily Trivy scan of the running containers' images, with the findings that have a fix first; it reports, it doesn't change anything.
- **Containers** (*Maintenance*): each container follows the newest image of its line (InfluxDB 2.x, Grafana 13.x, Alpine where it exists), so security fixes come with the regular update. A restore point is made first, and a container that doesn't come back healthy is rolled back.
- **Backups** (*Maintenance*): restore points (data and container versions, made before every update and release, or by hand), exports for a new appliance, and the files a release replaced. Download, restore, upload or delete them there.
- **Appliance releases:** a banner appears when GitHub has a newer release, or when benchmarkle supports something this appliance doesn't. *Update appliance* installs it in place, backed up and rolled back if a step fails.
- **Or move to a fresh appliance** and migrate your data.

→ [Updating the appliance](updates.md) · [Switching appliances](switching-appliances.md) · [What changed](../CHANGELOG.md)
