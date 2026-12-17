# Security

What the appliance exposes, what it holds, what someone who broke into it could do with that, and how to keep the damage small. Read this before you make the appliance reachable from the internet ([External access](external-access.md)), and keep the [checklist at the end](#if-the-appliance-is-compromised) for a bad day.

## In short

Do these when the appliance is reachable from the internet:

1. **Google sign-in for everything opened from outside** (*Setup → 6 Google sign-in*, [below](#google-sign-in-for-access-from-outside)): the landing page, the Research Builder, Grafana, Portainer and GO-EUC Web then need a Google sign-in by an address you allow, with Google's 2-step verification, and the appliance password alone no longer gets anyone in from outside.
2. **A long login password.** `goeucadmin` guards the web page, SSH and `sudo`, and there is no lockout after failed logins. The setup wizard asks for at least 8 characters; use a passphrase of a few words.
3. **Keep `/config.txt` off the internet.** It holds every appliance password and has no login. The appliance answers it only on its local subnet, and refuses any request that came through a reverse proxy (which adds `X-Forwarded-For` or `Forwarded`), because a proxy's own address is often local. An appliance from before that rule gets it with *Update appliance* ([Updating the appliance](updates.md)); until then, block `/config.txt` on your proxy.
4. **Sign the appliance out of each cloud after its setup:** *Sign out* on the Azure, AWS and Google Cloud cards ([below](#cloud-sign-ins-sign-out-after-setup)). Research keeps running: GitHub signs in to the clouds itself.
5. **A dedicated, least-privilege account for each hypervisor:** the appliance keeps the account you set up a hypervisor with, for monitoring and the Research Builder's check ([below](#hypervisor-accounts-on-the-appliance)). Use a dedicated account with only the privileges benchmarkle lists, not your administrator.
6. **Forward only 80 and 443.** Never 22 (SSH, which accepts passwords), 8086 (InfluxDB) or 9443 (Portainer).
7. **Give the GitHub token an expiry date**, and set a spending limit on the Anthropic key.

## What is reachable

With 80 and 443 forwarded (or 8080 and 4443, or through your reverse proxy), the internet reaches nginx. What it serves, to anyone who can reach it. A visitor counts as **external** when the request came through a reverse proxy (the proxy adds `X-Forwarded-For` or `Forwarded`) or from an address outside the appliance's local subnets; with Google sign-in on, external visitors need it for the pages marked below:

| Path | Who needs it from outside | Protected by |
|---|---|---|
| `/` landing page, `/api/` (everything the page can do), `/builder/` | you | external: **Google sign-in** when it is on, otherwise the appliance login; local: the appliance login |
| `/telegraf/` | your own test machines | appliance login (machines download from it, so never Google) |
| `/portainer/` | rarely anyone | external: Google sign-in when it is on; then Portainer's login |
| `/grafana/` | people looking at results | external: Google sign-in when it is on, which also signs you in to Grafana; local: Grafana's login |
| `/api/v2/`, `/influx/` (InfluxDB) | research VMs in the cloud, the analysis on GitHub | an InfluxDB token (machines, so never Google) |
| `/goeucweb/` | GO-EUC Web | external: Google sign-in when it is on |
| `/config.txt` (every appliance password) | nobody | **local subnet only**, no login; refused when it came through a reverse proxy |
| `/.well-known/acme-challenge/` | Let's Encrypt | nothing to protect |

On the local network only: the ISO server on 8090 (read-only, answers private addresses only), SSH on 22, InfluxDB's UI on 8086 and Portainer on 9443.

Your **local network is trusted**: anyone on the appliance's subnet (and on the extra networks of *Setup → Internal networks*, `APPLIANCE_EXTRA_LOCAL_SUBNETS`; private ranges only) can read `/config.txt` without a login. It holds every appliance login, `goeucadmin` and `recovery` included, the InfluxDB admin token, the Grafana and Portainer passwords and the Anthropic key, so that network effectively has full control of the appliance. Keep the appliance on a network only you and your admins use. `/config.txt` doesn't hold the GitHub token, the cloud sign-ins or the Prism Central check account.

## What the appliance holds

Everything below is root-only on the appliance (mode 600 or a root-only folder). None of it is in backups (`go-euc-backup` saves your data, Grafana and collector settings, not these), and the API never sends any of it to the browser. Secrets reach scripts on stdin or in their environment, never on a command line or in a log.

| What | Where | Lets an attacker | How to limit it | Revoke |
|---|---|---|---|---|
| `goeucadmin` login | the system, `appliance-login.env` | everything: web page, SSH, `sudo` | a long passphrase | `passwd`, then the web login (README → *Credentials and access*) |
| Recovery account (`recovery`) | the system | `sudo` on the console or SSH | random for each build, replaced on each appliance's first boot | `passwd recovery` |
| GitHub token | `/etc/go-euc/benchmarkle.env` | act on the benchmarkle repository as you: change environments, secrets and variables, register runners, push branches, open pull requests, start workflows (**including real, paid research runs**) | fine-grained, **only the benchmarkle repository**, the permissions in [Testing with benchmarkle](testing-with-benchmarkle.md#5-github-access-and-your-environment), an expiry date | GitHub → Settings → Developer settings → Fine-grained tokens → *Revoke* |
| Cloud sign-ins (Azure, AWS, Google) | `/var/lib/go-euc/azure`, `aws`, `gcloud` | act in the cloud **as you** while the sign-in lasts (Azure and Google: until revoked; AWS: up to 12 hours) | **sign out after setup** | *Sign out* on the card; at the provider, revoke your sessions |
| InfluxDB admin token | `credentials.env` | read, change or delete all data | – | replace the appliance (below) |
| Your environment's InfluxDB token | in GitHub (`INFLUXDB_TOKEN`) | read and write the Tests, Performance and OBUX buckets only | already scoped | delete it in InfluxDB, then *Set up environment* again |
| Grafana and Portainer admin | `credentials.env` | Grafana: dashboards and users. **Portainer: every container, so root** | keep `/portainer/` local | change the passwords |
| Anthropic API key | `credentials.env` | spend money on your Anthropic account | a monthly spending limit in the Anthropic console | Anthropic console → API keys |
| Collector settings you entered by hand (Prism Element, Proxmox) | `/etc/go-euc/collector-*.env`, `telegraf-*.env` | read your hypervisor's metrics, and whatever else that account may do | read-only accounts | change them on the hypervisor |
| Google sign-in client secret and session key | `/etc/go-euc/sso.env`, `/etc/go-euc/sso/oauth2.env` | with the session key: forge a sign-in session for the appliance (from outside, while Google sign-in is on); the client secret alone gets nobody into the appliance | – | reset the client secret in the Google Cloud Console, then save it again in the setup (a new session key is made) |
| Hypervisor accounts (the setup account: monitoring and the Builder's check) | `credentials.env`, `/etc/go-euc/collector-*.env` | whatever that account may do in vCenter or Prism Central | a dedicated account with only benchmarkle's privileges | change its password in vCenter or Prism Central, then run the setup again |
| Proxmox VE read-only token (`goeuc-monitor@pve!appliance`, made by the setup) | `credentials.env`, `/etc/go-euc/collector-proxmox.env` | read the cluster's configuration and metrics (role PVEAuditor): no changes | already read-only | delete the token in Proxmox VE (Datacenter → Permissions → API Tokens), or run the setup again (it makes a new one) |
| Self-hosted runner registration | `/var/lib/go-euc/runner` | take jobs from your environment, and with them its secrets | – | repository → Settings → Actions → Runners → remove `go-euc-<environment>` |
| Terraform state of Nutanix runs | `/var/lib/go-euc/tfstate` | the generated `adminuser` passwords of research VMs that still exist | the Janitor removes leftovers after 8 hours | the VMs go with the research |

The appliance does **not** hold your Prism Central admin password or your vCenter setup account's password: `NUTANIX_PASSWORD` and `VSPHERE_PASSWORD` are secrets of your GitHub environment only. The Proxmox VE root password is used once by the setup and stored nowhere: benchmarkle's own token (`PROXMOX_API_TOKEN`) is a secret of your GitHub environment only. The same goes for every cloud credential that research runs use: Azure, AWS and Google Cloud are reached from GitHub with OIDC (short-lived tokens, no stored keys), set up by each cloud's `Setup.ps1`.

**Your GitHub environment.** Whoever can start workflows in the benchmarkle repository with your environment can use all of its secrets in a workflow: `INFLUXDB_TOKEN`, `ANTHROPIC_API_KEY`, `NUTANIX_PASSWORD`, `VSPHERE_PASSWORD`, `PROXMOX_API_TOKEN`, `IMAGE_ADMIN_USERNAME`/`IMAGE_ADMIN_PASSWORD` (the appliance's `goeucadmin` login: the Nutanix images' failsafe admin) and the cloud roles. The GitHub token on the appliance can do that: it can push a branch and start a workflow from it. GitHub can limit an environment to deployments from `main` (environment → *Deployment branches*), but the Research Builder's *validate on the branch* then stops working. Your self-hosted runner only takes jobs that someone with write access started by hand or on a schedule: pull requests (also from forks) never run on it.

## Google sign-in for access from outside

*Setup → 6 Google sign-in* puts a Google sign-in in front of everything people open from outside: the landing page, `/api/`, the Research Builder, Grafana, Portainer and GO-EUC Web. Only the Google addresses you list get in, and a stolen or guessed appliance password is of no use from outside. Behind it runs [oauth2-proxy](https://oauth2-proxy.github.io/oauth2-proxy/) in the container `goeuc-oauth2` (read-only, no Linux capabilities), with nginx asking it before each external request.

- **2-step verification is Google's.** With Google Workspace an admin can require it for every account (Admin console → Security → 2-Step Verification → Enforcement); with a personal account, turn it on yourself. The appliance can't see whether it was used, so allow only accounts that have it. A sign-in lasts 12 hours; *Sign out of Google sign-in* on the card ends it sooner.
- **Continue with Google on the sign-in page** is a separate, simpler option in the same card. It works on the local network too, needs no DNS name or Google client of your own, and lets in only the addresses or Google Workspace domains you list. Google signs in through GO-EUC's sign-in relay (`https://auth.go-euc.com`, a Cloudflare Worker in [`cloudflare/auth-relay`](../cloudflare/auth-relay/README.md)), which sends the browser back with a note signed by the relay's Ed25519 key. The appliance checks the signature with the public key in its code, and only accepts the note for its own address, in the browser that started the sign-in, once, within two minutes. A domain counts only for Workspace accounts that Google confirms belong to it (`hd`), not for any Google account with such an address. **Out of the box, GO-EUC members (go-euc.com Workspace accounts) can sign in, with full access**, so the GO-EUC team can help on any appliance; the sign-in page and the first-boot wizard say so. If only your own people should get in, switch off *GO-EUC members* under *Setup → 6 Google sign-in*. The relay stores nothing; the appliance password keeps working when it or Google is down.
- **Who counts as external:** a request that came through a reverse proxy (the proxy adds `X-Forwarded-For` or `Forwarded`, which a browser never sends) or from an address outside the appliance's local subnets. Local requests keep the appliance login, so a Google problem can't lock you out. A VPN that rewrites addresses into your LAN (some subnet routers do) makes its users local too.
- **Not behind Google, because machines use them:** the InfluxDB API (`/api/v2/`, `/influx/`: tokens), `/telegraf/` downloads (the appliance login), the ISO server on 8090 (local network only), Let's Encrypt's validation, and `/config.txt` (local only, never through a proxy).
- **What it needs:** the appliance's public DNS name with HTTPS (*Setup → 1* and *3*; Google doesn't accept an IP address), and an OAuth client you create in the Google Cloud Console (Google doesn't let the appliance create one). The setup shows the exact *Authorized JavaScript origin* and *redirect URI* to enter.
- **Safe to switch on:** the setup saves the client and starts a test sign-in that enforces nothing. *Switch on* only works after an allowed address has signed in with that client. Changing the client means testing again; changing the allowed addresses applies at once.
- **One sign-in for the web interfaces.** Signed in with Google from outside, you're in the landing page, the API and the Research Builder without the appliance password, and in **Grafana** as your Google address (an Admin; Grafana creates the user the first time). GO-EUC Web has no login of its own. **Portainer** keeps its own login after Google: it can't take a sign-in from nginx, and its own Google option makes new users without admin rights. The InfluxDB UI (port 8086) is local-network only.
- **Grafana trusts only nginx.** nginx passes the address oauth2-proxy confirmed in `X-WEBAUTH-USER`, and always overwrites a header a visitor sends. Grafana's auth proxy (`/opt/influx-grafana/stack/grafana/sso.env`, its compose `env_file`) accepts it only from nginx's address on the stack network. If nginx's container gets a new address, run `sudo go-euc-sso.py apply` (the full update does it); until then Grafana shows its own login.
- **`/config.txt` is the backup.** On your local network, by IP address, every interface keeps its own login, with the passwords in `/config.txt`.
- **Switch it off** on the card, or from the console or SSH: `sudo go-euc-sso.py disable`. *Remove* also deletes the settings.
- **Stored:** the client secret and the session key, root-only (`/etc/go-euc/sso.env`, and the container's copy in `/etc/go-euc/sso/oauth2.env`). Not in `config.txt` or backups.

## Cloud sign-ins: sign out after setup

The appliance signs in to Azure, AWS and Google Cloud **as you** for two things only: running the cloud's `Setup.ps1`, and the Research Builder's read-only cloud check. Research runs don't use these sign-ins. After setup, click **Sign out** on the cloud's card under *Cloud Providers*:

- **Azure:** `az logout`, and the token cache and the appliance's cached Azure lists are removed.
- **AWS:** `aws logout`, and the cached session is removed.
- **Google Cloud:** `gcloud auth revoke`: the tokens are revoked at Google as well.

Sign in again when you need the setup or the Builder's check. A sign-in from your own account usually carries far more rights than the appliance needs (Azure `Setup.ps1` creates a managed identity with Contributor on the subscription, so it needs Owner), which is why it shouldn't stay.

## Hypervisor accounts on the appliance

Setting up Nutanix CE or VMware vSphere (*On-Prem Providers*) also starts that hypervisor's **monitoring** (a Telegraf collector on the appliance) and makes the setup account the Research Builder's check account. Both run without you, so the appliance keeps that account, root-only: in `/etc/go-euc/collector-<hypervisor>.env` and `credentials.env` (`SAVED_NUTANIX_CHECK_*`, `SAVED_VSPHERE_CHECK_*`). benchmarkle also keeps it as the GitHub secret `NUTANIX_PASSWORD` or `VSPHERE_PASSWORD`.

Whoever breaks into the appliance can use that account. So set the hypervisor up with a **dedicated account** that has only the privileges benchmarkle lists (vSphere: a role on a `benchmarkle@vsphere.local` user; Nutanix: a Prism Central user for benchmarkle), not your administrator. A collector that is already on keeps its own account; change it under *Monitoring settings* on the card, for example to a read-only one. *Remove* deletes the check account; *Stop* under Monitoring stops the collector (its settings stay until you change them).

**Proxmox VE** is different: the setup uses the root password once and keeps nothing of it. It makes a **read-only** token for the appliance (`goeuc-monitor@pve!appliance`, role PVEAuditor) for monitoring and the Builder's check, so an attacker on the appliance can read the cluster but not change it. benchmarkle's own token (`benchmarkle@pve!benchmarkle`, which can create and delete VMs) is only in your GitHub environment.

## Updates

Keep the appliance current: scheduled updates bring the OS and container fixes, and *Update appliance* installs newer releases, from a published GitHub release whose commit is checked, with a backup and roll-back. → [Updating the appliance](updates.md)

## Why there is no password vault

A vault on the appliance would have to unlock itself: research runs, timers and checks run with nobody there to type a passphrase. Its key would then sit on the same machine, and whoever has root on the appliance, or a copy of its disk, has that too. HashiCorp Vault or OpenBao would add a service to run, back up and unseal, without changing that.

What helps instead is what this page describes: little exposed, little stored, and what is stored able to do little. Encrypting the secrets with a key held in a TPM (`systemd-creds`, already on the appliance) would also protect a copied disk or exported VM. It is worth adding when the appliance's VM has a virtual TPM (the hypervisor has to provide one); without one, the key would be on the same disk.

## If the appliance is compromised

Work from the most powerful credential down. Do the revoking from another machine.

1. **Cut it off:** remove the port forwarding (or the reverse proxy rule) and power the appliance off. Keep the disk if you want to investigate.
2. **GitHub:** revoke the token (GitHub → Settings → Developer settings → Fine-grained tokens). In the benchmarkle repository: remove the runner `go-euc-<environment>` (Settings → Actions → Runners); look for unexpected branches, pull requests and workflow runs, and for changes to your environment's variables and secrets.
3. **Clouds:** revoke your sessions (Azure: Entra ID → your user → *Revoke sessions*; Google: your account's security page → third-party access → Google Cloud SDK; AWS: sign out and, if needed, revoke the role's active sessions). Look for resources you didn't create, and check the bills.
4. **Your environment's secrets:** in InfluxDB, delete the environment's token, then run *Set up environment* on the new appliance (it creates a new one). Replace the Anthropic key in the Anthropic console. Change Prism Central's admin password and the check account's, then run the Nutanix CE setup again; the same for vCenter (the setup account and the check account), then the vSphere setup. On Proxmox VE delete the tokens `benchmarkle@pve!benchmarkle` and `goeuc-monitor@pve!appliance`, then run the setup again (it makes new ones).
5. **Google sign-in:** reset the client secret in the Google Cloud Console (or delete the client and create a new one), and set it up again on the new appliance.
6. **Rebuild:** deploy a fresh appliance from the current release with a new `goeucadmin` password, and restore your data with [Switching appliances](switching-appliances.md). Don't reuse the old appliance's passwords: the backup doesn't contain them, and the new appliance makes its own.
7. **Images and VMs:** the Nutanix images' failsafe admin is the old `goeucadmin` login. Delete the images in Prism (the next research builds them again with the new login), and any research VMs that are still running.
