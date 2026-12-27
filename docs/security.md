# Security

What the appliance exposes, what it holds, what someone who broke into it could do with that, and how to keep the damage small. Read this before you make the appliance reachable from the internet ([External access](external-access.md)), and keep the [checklist at the end](#if-the-appliance-is-compromised) for a bad day.

## In short

Do these when the appliance is reachable from the internet:

1. **Add your own networks under *Setup → Internal networks*.** From outside them, only Google gets in ([below](#google-sign-in), always on): the landing page, the Research Builder, Grafana, Portainer and GO-EUC Web need *Continue with Google* by a GO-EUC member, with Google's 2-step verification, and the appliance password doesn't get anyone in. On the internal networks the password keeps working.
2. **A long login password.** `goeucadmin` guards the web page, SSH and `sudo`. The sign-in page pauses for a minute after five wrong passwords from one address; SSH has no such pause. First boot generates a random one (three groups of four, about 59 bits) and shows it on the VM console's login screen, so anyone with access to the VM console can read it, as with the break-glass password while setup runs. To keep it off the console, set your own `APPLIANCE_LOGIN_PASSWORD` in `config.env` with cloud-init (a passphrase of a few words).
3. **Keep `/config.txt` off the internet.** It holds every appliance password and has no login. The appliance answers it only on its local subnet, and refuses any request that came through a reverse proxy (which adds `X-Forwarded-For` or `Forwarded`), because a proxy's own address is often local. An appliance from before that rule gets it with *Update appliance* ([Updating the appliance](updates.md)); until then, block `/config.txt` on your proxy.
4. **Sign the appliance out of each cloud after its setup:** *Sign out* on the Azure, AWS and Google Cloud cards ([below](#cloud-sign-ins-sign-out-after-setup)). Research keeps running: GitHub signs in to the clouds itself.
5. **A dedicated, least-privilege account for each hypervisor:** the appliance keeps the account you set up a hypervisor with, for monitoring and the Research Builder's check ([below](#hypervisor-accounts-on-the-appliance)). Use a dedicated account with only the privileges benchmarkle lists, not your administrator.
6. **Forward only 80 and 443.** Never 22 (SSH, which accepts passwords), 3900 (S3), 8086 (InfluxDB) or 9443 (Portainer).
7. **Give the GitHub token an expiry date**, and revoke a Claude token you no longer use (claude.ai → Settings).

## What is reachable

With 80 and 443 forwarded (or 8080 and 4443, or through your reverse proxy), the internet reaches nginx. What it serves, to anyone who can reach it. A visitor counts as **external** when the request came through a reverse proxy (the proxy adds `X-Forwarded-For` or `Forwarded`) or from an address outside the appliance's internal networks; external visitors need Google sign-in for the pages marked below:

| Path | Who needs it from outside | Protected by |
|---|---|---|
| `/` landing page, `/api/` (everything the page can do), `/builder/` | you | the sign-in page (`/login`): the password or *Continue with Google*; external: **only Google** when that is on |
| `/telegraf/` | your own test machines | appliance login, HTTP basic auth (machines download from it, so never Google) |
| `/portainer/` | rarely anyone | external: Google first when *only Google* is on; then Portainer's login |
| `/grafana/` | people looking at results | external: Google when *only Google* is on, which also signs you in to Grafana; local: Grafana's login |
| `/api/v2/`, `/influx/` (InfluxDB) | research VMs in the cloud, the analysis on GitHub | an InfluxDB token (machines, so never Google) |
| `/ping`, `/ready`, `/health` (exact paths) | InfluxDB clients (OBUX pings before it writes), InfluxDB's web UI | none: InfluxDB answers them without a token too; they tell only that InfluxDB is up |
| `/go-euc/` (the S3 bucket `go-euc`) | GitHub's runners, S3 clients | no sign-in page: every request signed with an access key, checked by Garage |
| `/files/` (S3 file browser) | people looking at files | the sign-in page, external: **only Google**; no login of its own, so everyone signed in can read, upload and delete |
| `/ui/`, `/v2/` (S3 storage's web interface) | rarely anyone | the sign-in page, external: **only Google**; then Garage's admin token |
| `/goeucweb/` | GO-EUC Web | external: Google when *only Google* is on |
| `/config.txt` (every appliance password) | nobody | **local subnet only**, no login; refused when it came through a reverse proxy |
| `/.well-known/acme-challenge/` | Let's Encrypt | nothing to protect |

On the local network only: the ISO server on 8090 (read-only, answers private addresses only), SSH on 22, S3 storage on 3900 (every request signed with an access key), InfluxDB's UI on 8086 and Portainer on 9443.

Your **local network is trusted**: anyone on the appliance's subnet (and on the extra networks of *Setup → Internal networks*, `APPLIANCE_EXTRA_LOCAL_SUBNETS`; private ranges only) can read `/config.txt` without a login. It holds every appliance login, `goeucadmin` and `recovery` included, the InfluxDB admin token, and the Grafana and Portainer passwords, so that network effectively has full control of the appliance. Keep the appliance on a network only you and your admins use. `/config.txt` doesn't hold the GitHub token, the Claude token, the cloud sign-ins or the Prism Central check account.

## What the appliance holds

Everything below is root-only on the appliance (mode 600 or a root-only folder). None of it is in backups (an export saves your data, Grafana and collector settings; a restore point your data, Grafana and Portainer, and with InfluxDB's data also InfluxDB's own users and API tokens), and the API never sends any of it to the browser. Backups are root-only too; *Maintenance → Backups* can download one to a signed-in user, and every download is logged with who asked (`journalctl -t go-euc-backup`). Secrets reach scripts on stdin or in their environment, never on a command line or in a log.

| What | Where | Lets an attacker | How to limit it | Revoke |
|---|---|---|---|---|
| `goeucadmin` login | the system, `appliance-login.env` | everything: web page, SSH, `sudo` | a long passphrase | `passwd`, then the web login (README → *Credentials and access*) |
| Recovery account (`recovery`) | the system | `sudo` on the console or SSH | random for each build, replaced on each appliance's first boot | `passwd recovery` |
| GitHub token | `/etc/go-euc/benchmarkle.env` | act on the benchmarkle repository as you: change environments, secrets and variables, register runners, push branches, open pull requests, start workflows (**including real, paid research runs**) | fine-grained, **only the benchmarkle repository**, the permissions in [Testing with benchmarkle](testing-with-benchmarkle.md#5-github-access-and-your-environment), an expiry date | GitHub → Settings → Developer settings → Fine-grained tokens → *Revoke* |
| Cloud sign-ins (Azure, AWS, Google) | `/var/lib/go-euc/azure`, `aws`, `gcloud` | act in the cloud **as you** while the sign-in lasts (Azure and Google: until revoked; AWS: up to 12 hours) | **sign out after setup** | *Sign out* on the card; at the provider, revoke your sessions |
| InfluxDB admin token | `credentials.env` | read, change or delete all data | – | replace the appliance (below) |
| Your environment's InfluxDB token | in GitHub (`INFLUXDB_TOKEN`) | read and write the Tests, Performance and OBUX buckets only | already scoped | delete it in InfluxDB, then *Set up environment* again |
| Your environment's S3 key | in GitHub (`S3_ACCESS_KEY`, `S3_SECRET_KEY`) and in Garage | read, change or delete the objects in the bucket `go-euc`, also from the internet | already limited to that bucket | delete it in `/ui/`, then *Set up environment* again |
| The S3 file browser's key (`file-browser`) | `stack/garage/files.env` | read, change or delete the objects in the buckets it may use | only `go-euc` and buckets it is given or makes | delete it in `/ui/`, and `files.env` and `files-initialized` in `stack/garage/`; then `sudo go-euc-s3.py apply` makes a new one |
| S3 access key and Garage admin token | `stack/garage/garage.env` | the key: read, change or delete the objects; the token: every bucket and key | a key per tool, for only its buckets | the key: replace it in `/ui/`; the token: change it in `garage.env` and recreate the container |
| Grafana and Portainer admin | `credentials.env` | Grafana: dashboards and users. **Portainer: every container, so root** | keep `/portainer/` local | change the passwords |
| Claude token (`claude setup-token`) | `credentials.env` (not `config.txt`) | use your Claude Team seat's limits as you | saved only by a GO-EUC member signed in with Google; valid for a year | claude.ai → Settings (Claude Code tokens), then *Remove* on the card |
| MCP access tokens | `/etc/go-euc/mcp-tokens.json` (fingerprints only) | from the appliance's network: everything the Testing section's buttons can do (open pull requests, start runs) | refused from outside; Claude Code asks before each tool unless allowed | *Setup → Claude → Revoke* |
| Collector settings you entered by hand (Prism Element, Proxmox) | `/etc/go-euc/collector-*.env`, `telegraf-*.env` | read your hypervisor's metrics, and whatever else that account may do | read-only accounts | change them on the hypervisor |
| Web sessions (password and Google) | `/var/lib/go-euc/web-sessions.json` (hashes of the session cookies) | nothing on their own: the file holds hashes, not the cookies | – | changing the `goeucadmin` web password ends every session |
| Hypervisor accounts (the setup account: monitoring and the Builder's check) | `credentials.env`, `/etc/go-euc/collector-*.env` | whatever that account may do in vCenter or Prism Central | a dedicated account with only benchmarkle's privileges | change its password in vCenter or Prism Central, then run the setup again |
| Proxmox VE read-only token (`goeuc-monitor@pve!appliance`, made by the setup) | `credentials.env`, `/etc/go-euc/collector-proxmox.env` | read the cluster's configuration and metrics (role PVEAuditor): no changes | already read-only | delete the token in Proxmox VE (Datacenter → Permissions → API Tokens), or run the setup again (it makes a new one) |
| Self-hosted runner registration | `/var/lib/go-euc/runner` | take jobs from your environment, and with them its secrets. Its jobs can also put questions to Claude on your seat (`/run/go-euc-claude/analysis.sock`: text only, no tools), without seeing the token | – | repository → Settings → Actions → Runners → remove `go-euc-<environment>` |
| Terraform state of Nutanix runs | `/var/lib/go-euc/tfstate` | the generated `adminuser` passwords of research VMs that still exist | `Remove-StaleResources.ps1` on the runner removes leftovers (benchmarkle's Janitor doesn't sweep on-prem) | the VMs go with the research |

The appliance does **not** hold your Prism Central admin password or your vCenter setup account's password: `NUTANIX_PASSWORD` and `VSPHERE_PASSWORD` are secrets of your GitHub environment only. The Proxmox VE root password is used once by the setup and stored nowhere: benchmarkle's own token (`PROXMOX_API_TOKEN`) is a secret of your GitHub environment only. The same goes for every cloud credential that research runs use: Azure, AWS and Google Cloud are reached from GitHub with OIDC (short-lived tokens, no stored keys), set up by each cloud's `Setup.ps1`.

**Your GitHub environment.** Whoever can start workflows in the benchmarkle repository with your environment can use all of its secrets in a workflow: `INFLUXDB_TOKEN`, `S3_ACCESS_KEY`/`S3_SECRET_KEY`, `NUTANIX_PASSWORD`, `VSPHERE_PASSWORD`, `PROXMOX_API_TOKEN`, `IMAGE_ADMIN_USERNAME`/`IMAGE_ADMIN_PASSWORD` (the appliance's `goeucadmin` login: the Nutanix images' failsafe admin) and the cloud roles. The GitHub token on the appliance can do that: it can push a branch and start a workflow from it. GitHub can limit an environment to deployments from `main` (environment → *Deployment branches*), but the Research Builder's *validate on the branch* then stops working. Your self-hosted runner only takes jobs that someone with write access started by hand or on a schedule: pull requests (also from forks) never run on it.

## Google sign-in

The sign-in page always offers **Continue with Google**, next to the password; it isn't a setting. It needs no Google client or DNS name of your own: Google signs in through GO-EUC's sign-in relay (`https://auth.go-euc.com`, a Cloudflare Worker in [`cloudflare/auth-relay`](../cloudflare/auth-relay/README.md)), the one fixed Google callback for every appliance, which sends the browser back to the appliance it came from.

- **What the appliance trusts:** the relay sends back a note (the Google address, Google's `hd` Workspace domain, the appliance's own address, a one-time code, two minutes) signed with its Ed25519 key. The appliance checks the signature with the public key in its code, and accepts the note only for its own address, in the browser that started the sign-in (the code is in a cookie there), once. The relay stores nothing and has no logging of its own.
- **Who gets in: GO-EUC members only,** go-euc.com Google Workspace accounts, with full access, so the GO-EUC team can help on any appliance; the sign-in page and the VM console's login screen say so. The relay's Google client is *Internal* to the GO-EUC Workspace, so Google itself refuses every other account; the appliance checks it again (Google's `hd` claim must be `go-euc.com`). Always on: the GO-EUC tunnel and Grafana's single sign-on depend on it.
- **2-step verification is Google's.** With Google Workspace an admin can require it for every account (Admin console → Security → 2-Step Verification → Enforcement); with a personal account, turn it on yourself. The appliance can't see whether it was used; the GO-EUC Workspace enforces it.
- **A Google session is an appliance session:** the same cookie as the password gives, with *Keep me signed in* (7 days, otherwise at most 12 hours); *Sign out* ends it, and changing the `goeucadmin` web password ends every session.
- **When the relay or Google is down,** the password keeps working on the local network.

### From outside, only Google

Always on, not a setting. Everything people open from outside needs a session started with *Continue with Google* by a GO-EUC member: the landing page, `/api/`, the Research Builder, Grafana, Portainer and GO-EUC Web. The password and HTTP basic auth don't let anyone in from outside, so a stolen or guessed password is of no use there.

- **Who counts as external:** a request that came through a reverse proxy (the proxy adds `X-Forwarded-For` or `Forwarded`, which a browser never sends) or from an address outside the appliance's local subnets. Local requests keep the password, so a Google problem can't lock you out. Your own other subnets (a management LAN, the network your workstation is on) count as local once you add them under *Setup → Internal networks*; until then, people there need Google too. Someone who isn't a GO-EUC member and isn't on an internal network adds their network with SSH or on the VM console: `APPLIANCE_EXTRA_LOCAL_SUBNETS='10.20.0.0/24'` in `/etc/go-euc/config.env`, then `sudo go-euc-local-access.sh && sudo go-euc-sso.py apply`. A VPN that rewrites addresses into your LAN (some subnet routers do) makes its users local too.
- **Not behind Google, because machines use them:** the InfluxDB API (`/api/v2/`, `/influx/`: tokens), `/telegraf/` downloads (basic auth), the ISO server on 8090 (local network only), Let's Encrypt's validation, and `/config.txt` (local only, never through a proxy).
- **One sign-in for the web interfaces.** Signed in with Google from outside, you're in the landing page, the API and the Research Builder, and in **Grafana** as your Google address (an Admin; Grafana creates the user the first time). GO-EUC Web has no login of its own. **Portainer** keeps its own login after Google. The InfluxDB UI (port 8086) is local-network only.
- **Grafana trusts only nginx.** nginx passes the Google address of the session in `X-WEBAUTH-USER`, and always overwrites a header a visitor sends. Grafana's auth proxy (`/opt/influx-grafana/stack/grafana/sso.env`, its compose `env_file`) accepts it only from nginx's address on the stack network. If nginx's container gets a new address, run `sudo go-euc-sso.py apply` (the full update does it); until then Grafana shows its own login.
- **`/config.txt` is the backup.** On your local network, by IP address, every interface keeps its own login, with the passwords in `/config.txt`.
- **Earlier releases** had two switches here (*Setup → 6 Google sign-in*): *Continue with Google* for GO-EUC members, and *From outside, only Google* (off by default). The update removes both: Google sign-in and *from outside, only Google* are always on. Add the networks of people who sign in with the password under *Setup → Internal networks*. An appliance from before v5.0 also loses the old sign-in container (`goeuc-oauth2`), its client settings and its allowed addresses; delete the old OAuth client in the Google Cloud Console.

## GO-EUC tunnel

*Setup → Access → GO-EUC tunnel* makes the appliance reachable at `https://<first name>.go-euc.com` through a Cloudflare Tunnel in GO-EUC's Cloudflare account ([how it works](external-access.md#go-euc-tunnel-no-public-ip-needed)).

- **Only GO-EUC members set it up.** The card starts a Google sign-in through the relay (as *Continue with Google*, with `profile` for the first name). The relay creates the tunnel only for a go-euc.com Workspace account, and only for the appliance that started the sign-in: the note carries a hash of a secret that never leaves the appliance, and the appliance sends the secret straight to the relay (`POST /tunnel`), never through the browser. The connector token comes back the same way and is kept root-only in `/etc/go-euc/tunnel-token.env`.
- **Everything through the tunnel is "from outside":** `cloudflared` reaches nginx on a port of its own (8443, on the Docker network, not published), and nginx treats every request there as external. So only a session started with *Continue with Google* gets in, the password and basic auth don't (except `/telegraf/`), and `/config.txt` answers 403. The InfluxDB API keeps its tokens.
- **Only the owner, by default:** through the tunnel, *Continue with Google* lets in only the member who set the tunnel up (`TUNNEL_EMAIL`). The card can add GO-EUC members by address, or open it to every GO-EUC member (`/etc/go-euc/tunnel-access.env`, `TUNNEL_ACCESS=owner|list|members`). Tunnel names are first names, so they're easy to guess: with every member allowed, one member's phished Google account would open every lab that allows that. The rule is checked at sign-in and on every request (nginx passes `X-GOEUC-Tunnel`, which a client can't set), so narrowing it ends the other sessions at once. The local network keeps its own rules.
- **No silent takeover:** anyone can make a relay link that returns to their own server, so the relay never sends a tunnel note before the member confirms on its own page (name, appliance address, whether it moves their tunnel), with a warning when the address isn't private or on a lab network; the page can't be framed. A tunnel that is connected right now only moves for the appliance holding its connector token: a phished member can't lose a running tunnel, only get a new name for a server they confirmed. A secret built into the appliance wouldn't help here: every image (and the public repo) has it, including a fake appliance's.
- **Removing it:** *Remove* asks the relay to delete the tunnel and its DNS name, proving it holds the tunnel's token; then the appliance stops `cloudflared` and forgets the token. When the relay can't be reached, the appliance stops anyway and the name stays reserved for you until your next tunnel replaces it.
- **InfluxDB from outside:** `/influx/` and `/api/v2/` let a request in from outside only with an API token (`Authorization: Token …`, as Telegraf, Proxmox and the tools send) or with the appliance's own sign-in; the web UI and InfluxDB's sign-in (`/api/v2/signin`, basic auth) aren't open to the internet. `/influx/health` and `/influx/ping` stay open. The local network is unchanged.
- **Rate limit:** `/telegraf/` from outside takes at most 30 requests a minute per visitor (a burst of 20), against password guessing; through the tunnel the visitor is Cloudflare's `CF-Connecting-IP`. The local network isn't limited.
- **Other go-euc.com sites can't act for you:** every tunnel and the website are the same *site* to a browser, so `SameSite` cookies don't keep them apart. The appliance's API refuses a POST whose `Origin` isn't the appliance itself (or, without `Origin`, whose `Sec-Fetch-Site` is another site's); scripts without either (curl with basic auth) keep working. Its cookies have the `__Host-` prefix, so another `*.go-euc.com` site can't plant one (after the update everyone signs in once).
- **cloudflared reaches only nginx:** the tunnel is configured from GO-EUC's Cloudflare account, so whoever controls that account could otherwise point a member's tunnel at InfluxDB, Portainer, the appliance's SSH or the lab network. `cloudflared` runs on a Docker network of its own (`goeuc_tunnel_net`, bridge `br-goeuctun`) that only nginx shares, so Docker keeps it off the stack network, and firewall rules (chains `GOEUC-TUNNEL` and `GOEUC-TUNNEL-IN`, set by `go-euc-tunnel-firewall.service` before Docker starts) stop it starting connections to private addresses (RFC 1918, 100.64/10, link-local) or to the appliance itself. Replies to connections from the lab still pass (Docker may route the published web ports over that network). Only the internet stays open to it, for Cloudflare on port 7844.
- **The relay's Cloudflare token** (a Worker secret) can only edit tunnels in GO-EUC's account and DNS records of `go-euc.com`. The relay touches only records it created (their comment says `goeuc-tunnel <member>`), and keeps no other state.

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

Keep the appliance current: scheduled updates bring the OS and container fixes, and *Update appliance* installs newer releases, from a published GitHub release whose commit is checked, with a backup and roll-back. Each container follows the newest image of its line (InfluxDB 2.x, Grafana 13.x, nginx and Telegraf on Alpine, Portainer LTS), so upstream security fixes arrive with the next update, not only with an appliance release; a restore point is made first, and a container that doesn't come back healthy is rolled back. → [Updating the appliance](updates.md)

**Known vulnerabilities in the containers:** *Maintenance → Security scan* runs Trivy daily on the images of the running containers and shows the findings, with the ones that have a fix first; it reports, it never changes a container. The repository runs the same scan in CI on the images of the appliance's lines and on the repository itself: an end-of-life OS fails the check before it reaches a release, and a fixable critical vulnerability fails it for a pinned image and warns for a line (its fix comes with upstream's next image). → [Security scan](updates.md#security-scan)

## Why there is no password vault

A vault on the appliance would have to unlock itself: research runs, timers and checks run with nobody there to type a passphrase. Its key would then sit on the same machine, and whoever has root on the appliance, or a copy of its disk, has that too. HashiCorp Vault or OpenBao would add a service to run, back up and unseal, without changing that.

What helps instead is what this page describes: little exposed, little stored, and what is stored able to do little. Encrypting the secrets with a key held in a TPM (`systemd-creds`, already on the appliance) would also protect a copied disk or exported VM. It is worth adding when the appliance's VM has a virtual TPM (the hypervisor has to provide one); without one, the key would be on the same disk.

## If the appliance is compromised

Work from the most powerful credential down. Do the revoking from another machine.

1. **Cut it off:** remove the port forwarding (or the reverse proxy rule) and power the appliance off. Keep the disk if you want to investigate.
2. **GitHub:** revoke the token (GitHub → Settings → Developer settings → Fine-grained tokens). In the benchmarkle repository: remove the runner `go-euc-<environment>` (Settings → Actions → Runners); look for unexpected branches, pull requests and workflow runs, and for changes to your environment's variables and secrets.
3. **Clouds:** revoke your sessions (Azure: Entra ID → your user → *Revoke sessions*; Google: your account's security page → third-party access → Google Cloud SDK; AWS: sign out and, if needed, revoke the role's active sessions). Look for resources you didn't create, and check the bills.
4. **Your environment's secrets:** in InfluxDB, delete the environment's token, then run *Set up environment* on the new appliance (it creates a new one). Revoke the Claude token in your Claude account settings. Change Prism Central's admin password and the check account's, then run the Nutanix CE setup again; the same for vCenter (the setup account and the check account), then the vSphere setup. On Proxmox VE delete the tokens `benchmarkle@pve!benchmarkle` and `goeuc-monitor@pve!appliance`, then run the setup again (it makes new ones).
5. **Google sign-in:** nothing to reset: the new appliance has its own sessions. Add your internal networks again on the new appliance (*Setup → Internal networks*).
6. **Rebuild:** deploy a fresh appliance from the current release with a new `goeucadmin` password, and restore your data with [Switching appliances](switching-appliances.md). Don't reuse the old appliance's passwords: the backup doesn't contain them, and the new appliance makes its own.
7. **Images and VMs:** the Nutanix images' failsafe admin is the old `goeucadmin` login. Delete the images in Prism (the next research builds them again with the new login), and any research VMs that are still running.
