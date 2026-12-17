# GO-EUC sign-in relay

A Cloudflare Worker at `https://auth.go-euc.com` that gives every GO-EUC appliance **Continue with Google** on its sign-in page, without a DNS name or a Google OAuth client of its own. Google only ever redirects to this relay's fixed `/callback`; the relay sends the browser back to the appliance it came from.

## How a sign-in works

1. The appliance's sign-in page asks the appliance for a one-time code (`POST /api/session/google/start`). The appliance remembers it for 10 minutes and puts it in a cookie for this browser only.
2. The browser goes to `https://auth.go-euc.com/start?return=<appliance origin>&nonce=<code>`. The relay signs both into the OAuth `state` (HMAC, 10 minutes) and sends the browser to Google (`openid email`).
3. Google returns to `https://auth.go-euc.com/callback`. The relay checks the state, exchanges the code with the client secret, and checks the ID token's issuer, audience, expiry and `email_verified`.
4. The relay sends the browser to `<appliance origin>/login/google/callback?note=<note>`. The note says `{email, hd, aud: appliance origin, nonce, iat, exp}` (valid for 2 minutes) and is signed with the relay's **Ed25519** key.
5. The appliance (`go-euc-webfiles.py`) checks the signature with the public key built into it (`GOOGLE_RELAY_KEY`), that the note is for its own origin and this browser's unused code, and that the address is on its allow-list: an address, or a Google Workspace domain confirmed by Google's `hd` claim. Then it starts the same session as the password. GO-EUC members (`go-euc.com` Workspace accounts) are on every appliance's list out of the box; its owner can switch that off.

The relay stores nothing and has no logging of its own. A note is useless on any other appliance or in any other browser, and only once. The appliance password keeps working when the relay or Google is down.

## Settings

| Name | Where | What |
|---|---|---|
| `GOOGLE_CLIENT_ID` | `wrangler.toml` `[vars]` | The Google OAuth client (Web application) whose only redirect URI is `https://auth.go-euc.com/callback` |
| `GOOGLE_CLIENT_SECRET` | secret | That client's secret |
| `SIGNING_KEY` | secret | Ed25519 private key, PKCS#8 DER, base64 |
| `STATE_KEY` | secret | A random string (signs the state that travels through Google) |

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

## Changing the signing key

Every appliance holds the public key in its code, so a new key needs a new appliance release: release the new public key first, then switch the relay's `SIGNING_KEY`. Appliances that haven't updated yet get *Google sign-in didn't work* until they do; their password keeps working.
