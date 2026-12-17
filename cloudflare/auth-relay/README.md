# GO-EUC sign-in relay

A Cloudflare Worker at `https://auth.go-euc.com` that gives every GO-EUC appliance **Continue with Google** on its sign-in page, without a DNS name or a Google OAuth client of its own. Google only ever redirects to this relay's fixed `/callback`; the relay sends the browser back to the appliance it came from.

## How a sign-in works

1. The appliance's sign-in page asks the appliance for a one-time code (`POST /api/session/google/start`). The appliance remembers it for 10 minutes and puts it in a cookie for this browser only.
2. The browser goes to `https://auth.go-euc.com/start?return=<appliance origin>&nonce=<code>`. The relay signs both into the OAuth `state` (HMAC, 10 minutes) and sends the browser to Google (`openid email`).
3. Google returns to `https://auth.go-euc.com/callback`. The relay checks the state, exchanges the code with the client secret, and checks the ID token's issuer, audience, expiry and `email_verified`.
4. The relay sends the browser to `<appliance origin>/login/google/callback?note=<note>`. The note says `{email, hd, aud: appliance origin, nonce, iat, exp}` (valid for 2 minutes) and is signed with the relay's **Ed25519** key.
5. The appliance (`go-euc-webfiles.py`) checks the signature with the public key built into it (`GOOGLE_RELAY_KEY`), that the note is for its own origin and this browser's unused code, and that it is a GO-EUC member: Google's `hd` claim must be `go-euc.com` (the Google client is *Internal* to that Workspace, so Google refuses other accounts first). Then it starts the same session as the password. The owner of an appliance can switch Continue with Google off.

The relay stores nothing and has no logging of its own. A note is useless on any other appliance or in any other browser, and only once. The appliance password keeps working when the relay or Google is down.

## GO-EUC tunnels

The relay also hands out **GO-EUC tunnels**: a Cloudflare Tunnel in GO-EUC's Cloudflare account that makes a member's appliance reachable at `https://<first name>.go-euc.com` (appliance side: `go-euc-tunnel.py`, *Setup → Access → GO-EUC tunnel*).

1. The appliance's card asks for a one-time code (`POST /api/tunnel/start`) and also makes a **secret**, which it keeps. The browser goes to `/start?return=<origin>&nonce=<code>&purpose=tunnel&claim=<SHA-256 of the secret>`; the relay asks Google for `openid email profile`.
2. On `/callback` the relay requires a go-euc.com Workspace account (`hd`) and shows a **confirmation page**: the name the member gets, the appliance's address, and whether it moves their tunnel. An address that isn't private or on a lab network (10.x, 172.16–31.x, 192.168.x, 100.64/10, `.local`, `.lan`, a single-label name or a `*.go-euc.com` name) gets a warning: anyone can make a `/start` link that returns to their own server. A tunnel that is **connected** right now can't be moved from another appliance; the page says to *Remove* it there first. The page can't be framed.
3. *Set up* posts a signed, five-minute confirmation to `POST /tunnel/confirm`, and only then does the relay send the browser to `<origin>/api/tunnel/callback?note=<note>`. The note adds `purpose: "tunnel"`, the first and last name, the claim, and what was confirmed (`host`, `moves`).
4. The appliance checks the note as for a sign-in (signature, its own origin, this browser's code), then sends the note **and the secret** straight to `POST /tunnel` (server to server, never through the browser).
5. The relay checks its own signature, that the secret matches the claim, that the note is under two minutes old and was confirmed. Then it:
   - looks for the member's tunnel: a CNAME in the zone whose comment is `goeuc-tunnel <email>`. A member who has one keeps its name;
   - refuses (409) when the name or the move isn't what the member confirmed, and when that tunnel is connected (Cloudflare's tunnel status) unless the request carries its current connector token (`current`, sent by the appliance running it, for *Set up again*);
   - otherwise picks the first free name: first name, first name and last initial, first name and last name, first name and a number (accents removed, reserved names skipped);
   - creates a tunnel (`config_src: cloudflare`) whose only route sends that name to `https://goeuc-nginx:8443` (nginx's tunnel-only port on the appliance's Docker network), creates or updates the proxied CNAME to `<tunnel id>.cfargotunnel.com`, and deletes the member's previous tunnel;
   - returns `{hostname, token}`: the connector token for `cloudflared`.

Who gets in through a tunnel is the appliance's business: its own sign-in page, with *Continue with Google* for GO-EUC members (no Cloudflare Access in front).
6. `POST /tunnel/remove {token}` deletes the tunnel and its CNAME, for whoever holds the tunnel's current connector token (the appliance running it).

No database: the DNS record's comment says whose a name is. The relay only touches records with a `goeuc-tunnel ` comment.

## Settings

| Name | Where | What |
|---|---|---|
| `GOOGLE_CLIENT_ID` | `wrangler.toml` `[vars]` | The Google OAuth client (Web application) whose only redirect URI is `https://auth.go-euc.com/callback` |
| `GOOGLE_CLIENT_SECRET` | secret | That client's secret |
| `SIGNING_KEY` | secret | Ed25519 private key, PKCS#8 DER, base64 |
| `STATE_KEY` | secret | A random string (signs the state that travels through Google) |
| `MEMBER_DOMAIN` | `wrangler.toml` `[vars]` | Who may get a tunnel: the Google Workspace domain (`go-euc.com`) |
| `TUNNEL_DOMAIN` | `wrangler.toml` `[vars]` | The zone the tunnels' names live in (`go-euc.com`) |
| `CF_ACCOUNT_ID`, `CF_ZONE_ID` | `wrangler.toml` `[vars]` | GO-EUC's Cloudflare account and that zone (the zone's *Overview* page, right column). Empty: no tunnels |
| `CF_API_TOKEN` | secret | Cloudflare API token for tunnels (below) |

## Setting it up

1. **Google Cloud Console** (a GO-EUC project): *Google Auth Platform*:
   - Branding: app name *GO-EUC Appliance*, support email, authorized domain `go-euc.com`.
   - Audience: *External*, then *Publish app*. `openid` and `email` need no Google verification.
   - Clients: *Create client* > *Web application*, with authorized redirect URI `https://auth.go-euc.com/callback`.
2. Put the client ID in `wrangler.toml` (`GOOGLE_CLIENT_ID`).
3. From this folder, with go-euc.com's DNS on the same Cloudflare account:

   ```bash
   npx wrangler login
   npx wrangler secret put GOOGLE_CLIENT_SECRET
   openssl genpkey -algorithm ed25519 -out relay.pem
   openssl pkey -in relay.pem -outform DER | base64 | tr -d '\n' | npx wrangler secret put SIGNING_KEY
   openssl rand -base64 48 | tr -d '\n' | npx wrangler secret put STATE_KEY
   npx wrangler deploy
   ```

4. The public key for the appliance (`GOOGLE_RELAY_KEY` in `appliance/maintenance/go-euc-webfiles.py`):

   ```bash
   openssl pkey -in relay.pem -pubout -outform DER | tail -c 32 | base64 | tr '+/' '-_' | tr -d '=\n'
   ```

   Keep `relay.pem` in a password manager, not in the repository.

## Setting up tunnels

1. Cloudflare dashboard → *My Profile* → *API Tokens* → *Create Token* → *Custom token*, named *GO-EUC tunnel relay*, with only:
   - Account → **Cloudflare Tunnel** → **Edit** (Account Resources: GO-EUC's account)
   - Zone → **DNS** → **Edit** (Zone Resources: Specific zone → `go-euc.com`)
2. Put the account ID and the zone ID in `wrangler.toml` (`CF_ACCOUNT_ID`, `CF_ZONE_ID`), then:

   ```bash
   npx wrangler secret put CF_API_TOKEN
   npx wrangler deploy
   ```

The Google client needs no change: `profile` (the first name) is a basic scope, like `email`.

## Changing the signing key

Every appliance holds the public key in its code, so a new key needs a new appliance release: release the new public key first, then switch the relay's `SIGNING_KEY`. Appliances that haven't updated yet get *Google sign-in didn't work* until they do; their password keeps working.
