# Reaching the appliance from the internet

Most labs only use the appliance on their own network, and nothing on this page is needed for that. Make it reachable from the internet when something outside your network has to use it. For example:

- a trusted **Let's Encrypt** certificate (Let's Encrypt must reach the appliance on port 80)
- test machines or benchmark runs in the **cloud** (Azure, GitHub runners) that send their data to the appliance's InfluxDB
- looking at **Grafana** from outside the lab

You need:
- a public IP address
- a **DNS name** that points at it, for example `goeuc.example.com` (an A record at your DNS provider)
- a router or firewall where you can forward ports, or a reverse proxy you already run

Pick one of the three setups below. The first is the default.

**GO-EUC members don't need any of this:** the [GO-EUC tunnel](#go-euc-tunnel-no-public-ip-needed) gives the appliance `https://<your first name>.go-euc.com` with a Google sign-in, without a public IP, DNS name, port forwarding or certificate.

## What's exposed, and what protects it

Forwarding 80 and 443 exposes the appliance's web server (nginx). Everything behind it has a login:

| Path | Protected by |
|---|---|
| `/` landing page, `/telegraf/`, `/api/` | appliance login (`goeucadmin` and its password from the VM console, or the one you set in `config.env`) |
| `/grafana/` | Grafana's own login |
| `/portainer/` | Portainer's own login |
| `/influx/` and `/api/v2/` (InfluxDB API) | an InfluxDB token |
| `/ping`, `/ready`, `/health` (InfluxDB's health checks) | none, as on InfluxDB itself (clients such as OBUX ping before they write) |
| `/config.txt` | **only readable from the appliance's own subnet**; from the internet, and for anything that came through a reverse proxy (wherever the proxy is), it returns 403 |
| `/goeucweb/` | none (GO-EUC Web) |

Not exposed unless you forward them as well: S3 storage (3900), InfluxDB's web UI (8086), Portainer direct (9443) and SSH (22). Don't forward those; use a VPN for remote administration instead.

Use strong passwords: `goeucadmin` gets a random one on first boot, and the other services get random ones (see `config.txt` on the appliance's subnet). Portainer controls every container on the appliance, so if you don't need it from outside, block `/portainer/` on your reverse proxy (setup 2) or keep the appliance internal.

**Before you forward anything, read [Security](security.md):** what the appliance holds, how to keep that small, and what to do if it is compromised. From outside, **only Google** gets in (always on): everything people open from outside needs *Continue with Google* by a GO-EUC member, with 2-step verification, and the password doesn't work there, while research VMs keep writing to InfluxDB with their tokens ([Security → Google sign-in](security.md#google-sign-in)).

## Setup 1 (default): forward 80 and 443 to the appliance

```mermaid
flowchart LR
    internet["Internet<br/>(Let's Encrypt, cloud VMs, browsers)"] -- "goeuc.example.com<br/>80, 443" --> router["Router<br/>public IP"]
    router -- "80 -> appliance:80<br/>443 -> appliance:443" --> appliance["GO-EUC appliance<br/>nginx"]
    lan["Lab network"] -- "https://appliance-ip/" --> appliance
```

1. **DNS:** create an A record, for example `goeuc.example.com`, pointing at your public IP.
2. **Router:** forward TCP **80** and TCP **443** to the appliance's IP address, on the same ports.
3. **Check:** from outside your network (for example a phone on mobile data), `http://goeuc.example.com/` should redirect to `https://goeuc.example.com/` and show a certificate warning. The warning is expected until the next step.
4. **Certificate:** on the landing page, go to **Setup → 3 Certificates** and enter the domain and your email. The appliance requests the certificate and installs it, and renewals are automatic. Everything the appliance hands out switches to the domain:
   - the Telegraf configs under `/telegraf/` use `https://goeuc.example.com/influx` with full TLS verification;
   - the Proxmox Metric Server settings use the domain;
   - links Grafana generates (*Share → Copy link*, alert notifications) start with `https://goeuc.example.com/grafana/` instead of `http://localhost/grafana/`.
5. **Test:** `https://goeuc.example.com/grafana/` opens Grafana without a certificate warning.

On your own network, keep using `https://<appliance-ip>/` or the DNS name. If the router doesn't support "NAT loopback" (hairpinning), the DNS name may not work from inside the lab. That's harmless; use the IP inside.

## Setup 2: through a reverse proxy you already run (one public IP)

Use this when ports 80 and 443 on your router already go to another web server, for example nginx, Nginx Proxy Manager, SWAG, Traefik or Caddy. One public IP is enough: the reverse proxy picks the destination by host name, so `goeuc.example.com` goes to the appliance and everything else keeps going where it goes today. The proxy and the appliance can be on different subnets, as long as the proxy can reach the appliance's IP on 443.

```mermaid
flowchart LR
    internet["Internet"] -- "80, 443" --> router["Router<br/>public IP"]
    router -- "80, 443" --> proxy["Reverse proxy<br/>(nginx, Nginx Proxy Manager, ...)"]
    proxy -- "goeuc.example.com<br/>-> https://appliance:443" --> appliance["GO-EUC appliance<br/>(self-signed certificate)"]
    proxy -- "other host names" --> other["Your other services"]
```

With a proxy in front, **the proxy holds the public certificate**: it answers Let's Encrypt for the host name, and the appliance keeps its self-signed certificate behind it. Most proxies (Nginx Proxy Manager, SWAG and similar) send a host name to **one IP address and port**. That's all the appliance needs.

1. **DNS:** an A record for `goeuc.example.com` pointing at your public IP (same as setup 1).
2. **Proxy host** for `goeuc.example.com`. The field names below are Nginx Proxy Manager's; other proxies have the same settings.

   | Setting | Value |
   |---|---|
   | Scheme | **`https`** |
   | Forward hostname / IP | the appliance's IP, e.g. `192.168.1.50` |
   | Forward port | **`443`** (`4443` if the appliance uses the alternative web ports) |
   | Websockets Support | **on** (Portainer's container consoles) |
   | Block Common Exploits | on or off, either works |
   | SSL tab | *Request a new SSL Certificate* (Let's Encrypt), **Force SSL** on, HTTP/2 on |
   | Advanced tab (custom nginx configuration) | `client_max_body_size 32m;` and `proxy_read_timeout 3600s;` |

   Why these values:
   - **Scheme `https` to port 443.** The appliance only serves pages over HTTPS. Port 80 on the appliance only redirects, so a proxy pointed at `http://<appliance>:80` would loop.
   - **The upstream certificate isn't checked.** Nginx Proxy Manager doesn't verify it by default, so the appliance's self-signed certificate is accepted.
   - **Upload size.** Telegraf and Proxmox write batches to `/influx/` of up to 25 MB; the 1 MB default rejects them with 413.
   - **Read timeout.** *Run Full Appliance Update* on the landing page can take many minutes.
3. **Don't** use *Setup → 3 Certificates* (Let's Encrypt) on the appliance in this setup. The proxy answers Let's Encrypt's checks for the host name itself, so the appliance's request would fail.

4. **Public host name:** on the landing page, *Setup → 1 Public host name*, enter `goeuc.example.com` (or `sudo go-euc-set-hostname goeuc.example.com`). The Telegraf downloads, the Proxmox Metric Server settings and the links Grafana generates (*Share → Copy link*, alert notifications) then use `https://goeuc.example.com/`. If the appliance is on the alternative ports but the proxy publishes it on 443, enter `goeuc.example.com:443`.

Inside the lab you can keep using `https://<appliance-ip>/`. Telegraf verification stays off with a host name alone (the appliance can't tell whether a trusted certificate is in front of it); set `insecure_skip_verify = false` yourself in configs for machines that go through the proxy.

Through the proxy, the InfluxDB web UI works at `/influx/` (the landing page's InfluxDB tile), with InfluxDB's own login. The InfluxDB API works through the proxy at `/influx` and `/api/v2`.

If your proxy is plain nginx, this is the same setup (on the proxy, not the appliance):

```nginx
server {
  listen 80;
  server_name goeuc.example.com;
  location /.well-known/acme-challenge/ { root /var/www/certbot; }   # the proxy's own Let's Encrypt
  location / { return 301 https://$host$request_uri; }
}
server {
  listen 443 ssl;
  server_name goeuc.example.com;
  ssl_certificate     /etc/letsencrypt/live/goeuc.example.com/fullchain.pem;  # the proxy's own certificate
  ssl_certificate_key /etc/letsencrypt/live/goeuc.example.com/privkey.pem;
  client_max_body_size 32m;
  proxy_read_timeout 3600s;
  location / {
    proxy_pass https://192.168.1.50:443;
    proxy_ssl_verify off;                  # appliance's self-signed certificate
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
    proxy_http_version 1.1;                # WebSockets (Portainer consoles)
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
  }
}
```

Requests through the proxy come from the proxy's address, so `/config.txt` is refused unless the proxy is on the appliance's own subnet. That's intended: read `config.txt` from inside the lab.

## Setup 3: the alternative ports (8080 / 4443), when 80 and 443 are already in use

Use this when ports 80 and 443 on your public IP already go somewhere else, and you can't or don't want to put a reverse proxy in front (setup 2). The appliance's web server then listens on **8080 (HTTP) and 4443 (HTTPS)**, and the router forwards those same ports. From the internet the appliance is at `https://goeuc.example.com:4443/`.

```mermaid
flowchart LR
    internet["Internet"] -- "80, 443" --> router["Router<br/>public IP"]
    router -- "80, 443" --> other["Your other services"]
    internet -- "https://goeuc.example.com:4443/" --> router
    router -- "8080 -> appliance:8080<br/>4443 -> appliance:4443" --> appliance["GO-EUC appliance<br/>nginx :8080 / :4443"]
    lan["Lab network"] -- "https://appliance-ip:4443/" --> appliance
```

1. **Switch the appliance's ports:**
   - **Landing page:** *Setup → 2 Web ports*, choose *Alternative*, then *Apply ports*. The page moves to `https://<appliance-ip>:4443/`. Your browser may ask for the appliance login and show the certificate warning again, because it's a new address.
   - **SSH or console:** `sudo go-euc-set-ports alternative` (`sudo go-euc-set-ports standard` switches back).
   - **Before the first boot** (cloud-init or `config.env`): `APPLIANCE_HTTP_PORT=8080` and `APPLIANCE_HTTPS_PORT=4443`.
2. **DNS:** an A record for `goeuc.example.com` pointing at your public IP (same as setup 1).
3. **Router:** forward the same ports:

   | External (router) | Internal (appliance) |
   |---|---|
   | TCP **4443** | appliance:**4443** |
   | TCP **8080** | appliance:**8080** (optional: it only redirects to 4443) |

Everything that contains the appliance's address follows the switch automatically: the Telegraf configs, `config.txt`, the install summary, the Proxmox Metric Server settings and Grafana's links. They all use `:4443`. Windows machines that already run Telegraf need the new config from `/telegraf/`, and Proxmox Metric Server needs the new port. InfluxDB's 8086, Portainer's 9443 and SSH 22 don't change.

**Certificates on the alternative ports.** Let's Encrypt always checks a domain on port **80**, and that can't be changed. With port 80 in use by something else, the appliance can't get a certificate by itself. You have two options:
- **Keep the self-signed certificate.** Browsers show a warning, and Telegraf skips verification (as in the lab). This is the simplest.
- **Pass the check through.** If whatever answers port 80 is a web server you control, have it send `http://goeuc.example.com/.well-known/acme-challenge/` to `http://<appliance-ip>:8080`. The appliance's *Let's Encrypt setup* then works, renewals included. If it's a reverse proxy anyway, setup 2 is simpler.

## GO-EUC tunnel: no public IP needed

For GO-EUC members (go-euc.com Google accounts). *Setup → Access → GO-EUC tunnel* → **Set up with Google**: you sign in with your GO-EUC Google account, GO-EUC's sign-in relay (`auth.go-euc.com`) creates a [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/) in GO-EUC's Cloudflare account, and the appliance starts `cloudflared` (container `goeuc-cloudflared`) with it. Within a minute the appliance answers at `https://<your first name>.go-euc.com`, with Cloudflare's certificate.

- **The address** is your Google account's first name, without accents (`José` → `jose`). When another member already has it: first name and your last name's initial (`ryan-v`), then the full last name, then a number. GO-EUC's own names (`www`, `auth` and the like) are never handed out.
- **One tunnel per member.** After the Google sign-in, GO-EUC's relay shows what will happen (your name, the appliance's address, whether it moves your tunnel) and asks you to confirm; it warns when the address isn't on a lab network. If you didn't just click *Set up with Google* on your own appliance, cancel. A tunnel that is **connected** only moves from the appliance running it: to move it, *Remove* it on the old appliance first (an old appliance that is gone or switched off doesn't block the move). *Remove* on the card deletes the tunnel and its address.
- **Who gets in:** through the tunnel only **Continue with Google** by the people the card allows: **only you** (who set the tunnel up) by default, you and the GO-EUC members you list, or every GO-EUC member. It's the appliance's own sign-in page, whatever *From outside, only Google* says: the landing page, `/api/`, the Research Builder, Grafana, Portainer and GO-EUC Web. The password works on the local network only. `/config.txt` is never served through the tunnel. Narrowing the choice ends the sessions of people no longer allowed at once; the local network isn't affected.
- **Machines keep their own access:** the InfluxDB API with a token (`https://<name>.go-euc.com/influx` or `/api/v2/`, see below), for test machines in the cloud, and the Telegraf downloads (`/telegraf/`: a signed-in browser, or basic auth for Windows machines, at most 30 requests a minute per visitor from outside). InfluxDB's web UI (`/influx/`) needs your sign-in first, then InfluxDB's own login; without a token, the InfluxDB API from outside needs it too. The tunnel's address becomes the appliance's **public host name** (*Setup → 1*), so the Telegraf configs and Grafana's links use `https://<name>.go-euc.com/`: Telegraf on Windows machines then reaches the appliance from anywhere (Windows machines that already run Telegraf need the new config from `/telegraf/`). *Remove* puts the previous public host name back, unless you changed it since.
- **Only the web server (443) goes through it**, the InfluxDB web UI at `/influx/` and the S3 bucket `go-euc` at `/go-euc/` (access key needed) included; not S3 storage's own port (3900), port 8086, Portainer's own port (9443) or SSH.
- **Needs:** outbound access from the appliance to Cloudflare on **port 7844** (TCP and UDP; `region1.v2.argotunnel.com`, `region2.v2.argotunnel.com`) and to `auth.go-euc.com` on 443. Nothing inbound.
- **Traffic passes through Cloudflare:** HTTPS ends at Cloudflare's edge and is encrypted again on the way to the appliance (`cloudflared`, then nginx's tunnel-only port 8443 on the Docker network). The tunnel lives in GO-EUC's Cloudflare account, under GO-EUC's name: use it for lab work, within [Cloudflare's terms](https://www.cloudflare.com/website-terms/).

## Using the appliance's InfluxDB from outside

Tools outside your network write to the appliance's InfluxDB through the web server:

| Tool expects | Use |
|---|---|
| a URL with a path (Telegraf, most clients) | `https://goeuc.example.com/influx` |
| InfluxDB at the root of a host:port (for example OBUX `/influxdburl` + `/influxdbport`, InfluxDB client libraries) | `https://goeuc.example.com` on port 443: the appliance answers `/api/v2/...` directly |

Give each tool a token that can only write to the buckets it needs. Create one in the InfluxDB UI (`https://<appliance-ip>/influx/` → *Load Data → API Tokens*). Don't hand out the admin token.

To check everything at once from a client, run `testing/checks/public_checks.sh <public-name> <appliance-ip>` from the repo (see [testing/README.md](../testing/README.md)).

## Troubleshooting

| Symptom | Check |
|---|---|
| Let's Encrypt on the appliance fails with "connection refused", "timeout" or "unauthorized" | The DNS name must resolve to your public IP (`nslookup goeuc.example.com 1.1.1.1`). External port 80 must reach the appliance's HTTP port: test `http://goeuc.example.com/.well-known/acme-challenge/test` from outside, which should return the appliance's 404, not your router's page. Behind a reverse proxy (setup 2), let the proxy get the certificate instead. |
| Through the proxy: "502 Bad Gateway" | The proxy host must use scheme **https** and port **443** (4443 with the alternative ports), and the proxy must reach the appliance's IP. Test from the proxy machine with `curl -k https://<appliance-ip>/grafana/`. |
| Through the proxy: "too many redirects" | The proxy host points at `http://<appliance>:80`. Use `https` and port 443. |
| Works inside the lab, not from outside | The router forward or the firewall rule is missing; or the ISP blocks inbound 80/443 (setup 3 uses 4443 instead). |
| Works from outside, not from inside with the DNS name | The router has no NAT loopback. Use the IP inside the lab, or add an internal DNS record pointing the name at the appliance (or the proxy). |
| Telegraf from outside: `x509: certificate is valid for ..., not ...` | Telegraf must use the DNS name, not the IP: download the config again from `/telegraf/` once Let's Encrypt is active. |
| Writes fail with `413 Request Entity Too Large` | Raise the reverse proxy's upload limit (`client_max_body_size 32m;`). |
| Portainer console doesn't open through the proxy | Turn on WebSocket support on the proxy. |
| `/config.txt` returns 403 | Expected from outside and through a proxy on another subnet. Read it from a machine on the appliance's subnet. |
| The landing page didn't come back after *Web ports* | Go to `https://<appliance-ip>:4443/` (alternative) or `https://<appliance-ip>/` (standard). From the console or SSH, `sudo go-euc-set-ports standard` puts everything back. |
