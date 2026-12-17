// GO-EUC sign-in relay (Cloudflare Worker): one fixed Google OAuth callback for every appliance, wherever it runs
// (private IP, lab host name). The appliance sends the browser to /start with its own address and a one-time code;
// Google returns to /callback here; the relay sends the browser back to the appliance with a short signed note
// ("this browser is name@example.com, for that appliance and that code"). The appliance checks the note with the
// relay's public key and its own allow-list. The relay stores and logs nothing.
//
// GO-EUC tunnels (purpose=tunnel): the same round trip through Google, but the note is for a tunnel. The appliance then
// sends it straight to POST /tunnel with the secret behind its "claim" (never through the browser); the relay creates a
// Cloudflare Tunnel in GO-EUC's account, named after the member's first name (<first name>.go-euc.com), and returns the
// connector token. One tunnel per member: a new one replaces the old. The DNS record's comment says whose it is, so the
// relay still keeps no state of its own. POST /tunnel/remove, with the connector token, deletes it again.
// With ACCESS_TEAM_DOMAIN set, every tunnel name also gets Cloudflare Access applications before its DNS name goes live:
// GO-EUC members sign in at Cloudflare (the Google Workspace login), and the machine paths (/api/v2, /influx, /telegraf)
// bypass Access. The appliance trusts Access's signed token (Cf-Access-Jwt-Assertion) with the application's AUD.
const NOTE_TTL = 120;   // seconds the note is valid
const STATE_TTL = 600;  // seconds for the round trip through Google
const GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth";
const GOOGLE_TOKEN = "https://oauth2.googleapis.com/token";
const NONCE_RE = /^[A-Za-z0-9_-]{22,64}$/;
const CLAIM_RE = /^[A-Za-z0-9_-]{43}$/;  // base64url SHA-256 of the appliance's secret
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const CF_API = "https://api.cloudflare.com/client/v4";
// Where the appliance's cloudflared container sends tunnel traffic: nginx's tunnel-only port on the appliance's Docker
// network (go-euc-sso.py renders it; nginx counts every request on it as from outside).
const TUNNEL_ORIGIN = "https://goeuc-nginx:8443";
// Names a member can't get: GO-EUC's own (present and likely future) and the usual service names.
const RESERVED = new Set(("www auth api app apps admin mail smtp imap pop ftp blog docs dev test staging status support " +
  "help shop store cdn static assets vpn remote portal login sso id account accounts my m mx ns1 ns2 autodiscover " +
  "autoconfig webmail tunnel tunnels relay go euc goeuc go-euc community events news forum wiki lab labs").split(" "));
const enc = new TextEncoder();
const dec = new TextDecoder();

const b64u = (bytes) => btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const fromB64u = (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (s.length % 4)) % 4)), (c) => c.charCodeAt(0));
const fromB64 = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));
const now = () => Math.floor(Date.now() / 1000);

const HEADERS = { "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff" };
const json = (status, data) => new Response(JSON.stringify(data), { status, headers: { ...HEADERS, "Content-Type": "application/json" } });
const redirect = (url) => new Response(null, { status: 302, headers: { ...HEADERS, Location: url } });
const page = (status, text) => new Response(
  `<!doctype html><meta charset="utf-8"><title>GO-EUC sign-in</title><body style="font-family:system-ui;background:#0f0e15;color:#eee;padding:40px"><h1 style="font-size:22px">GO-EUC sign-in</h1><p>${text}</p></body>`,
  { status, headers: { ...HEADERS, "Content-Type": "text/html; charset=utf-8" } });

// The appliance's own origin, https only, nothing else in it (no user info, path, query or fragment).
function applianceOrigin(value) {
  let url;
  try { url = new URL(value); } catch { return null; }
  if (url.protocol !== "https:" || url.username || url.password || url.search || url.hash || (url.pathname && url.pathname !== "/")) return null;
  return url.origin;
}

async function hmacKey(env) {
  return crypto.subtle.importKey("raw", enc.encode(env.STATE_KEY), { name: "HMAC", hash: "SHA-256" }, false, ["sign", "verify"]);
}

async function signState(env, data) {
  const body = b64u(enc.encode(JSON.stringify(data)));
  const sig = await crypto.subtle.sign("HMAC", await hmacKey(env), enc.encode(body));
  return `${body}.${b64u(sig)}`;
}

async function readState(env, state) {
  const [body, sig] = String(state || "").split(".");
  if (!body || !sig) return null;
  const ok = await crypto.subtle.verify("HMAC", await hmacKey(env), fromB64u(sig), enc.encode(body));
  if (!ok) return null;
  const data = JSON.parse(dec.decode(fromB64u(body)));
  return data.exp > now() ? data : null;
}

async function signNote(env, note) {
  const key = await crypto.subtle.importKey("pkcs8", fromB64(env.SIGNING_KEY), { name: "Ed25519" }, false, ["sign"]);
  const body = b64u(enc.encode(JSON.stringify(note)));
  const sig = await crypto.subtle.sign({ name: "Ed25519" }, key, enc.encode(body));
  return `${body}.${b64u(sig)}`;
}

// The relay's own note, checked with the public half of SIGNING_KEY (for POST /tunnel).
async function readNote(env, note) {
  const [body, sig] = String(note || "").split(".");
  if (!body || !sig) return null;
  const priv = await crypto.subtle.importKey("pkcs8", fromB64(env.SIGNING_KEY), { name: "Ed25519" }, true, ["sign"]);
  const { x } = await crypto.subtle.exportKey("jwk", priv);
  const pub = await crypto.subtle.importKey("jwk", { kty: "OKP", crv: "Ed25519", x }, { name: "Ed25519" }, false, ["verify"]);
  if (!(await crypto.subtle.verify({ name: "Ed25519" }, pub, fromB64u(sig), enc.encode(body)))) return null;
  const data = JSON.parse(dec.decode(fromB64u(body)));
  return data && data.exp > now() ? data : null;
}

async function start(request, env) {
  const url = new URL(request.url);
  const origin = applianceOrigin(url.searchParams.get("return"));
  const nonce = url.searchParams.get("nonce") || "";
  if (!origin || !NONCE_RE.test(nonce)) return page(400, "This link didn't come from a GO-EUC appliance's sign-in page.");
  const tunnel = url.searchParams.get("purpose") === "tunnel";
  const claim = url.searchParams.get("claim") || "";
  if (tunnel && !CLAIM_RE.test(claim)) return page(400, "This link didn't come from a GO-EUC appliance's tunnel card.");
  const state = await signState(env, { r: origin, n: nonce, exp: now() + STATE_TTL, ...(tunnel ? { p: "tunnel", c: claim } : {}) });
  const q = new URLSearchParams({
    client_id: env.GOOGLE_CLIENT_ID, redirect_uri: `${url.origin}/callback`, response_type: "code",
    // A tunnel is named after the member's first name: Google's profile claims (given_name, family_name).
    scope: tunnel ? "openid email profile" : "openid email", state, prompt: "select_account", access_type: "online",
  });
  return redirect(`${GOOGLE_AUTH}?${q}`);
}

async function callback(request, env) {
  const url = new URL(request.url);
  const st = await readState(env, url.searchParams.get("state")).catch(() => null);
  if (!st) return page(400, "This sign-in took too long or didn't start here. Go back to the appliance and try again.");
  const back = (why) => redirect(st.p === "tunnel" ? `${st.r}/?tunnel=failed&why=${encodeURIComponent(why)}#tunnelCard`
                                                   : `${st.r}/login?google=failed&why=${encodeURIComponent(why)}`);
  const code = url.searchParams.get("code");
  if (!code) return back(url.searchParams.get("error") === "access_denied" ? "cancelled" : "google");
  const res = await fetch(GOOGLE_TOKEN, {
    method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ code, client_id: env.GOOGLE_CLIENT_ID, client_secret: env.GOOGLE_CLIENT_SECRET,
                                redirect_uri: `${url.origin}/callback`, grant_type: "authorization_code" }),
  });
  if (!res.ok) return back("google");
  const tokens = await res.json();
  // The ID token comes straight from Google's token endpoint over TLS, so its claims are Google's own.
  let claims;
  try { claims = JSON.parse(dec.decode(fromB64u(String(tokens.id_token).split(".")[1]))); } catch { return back("google"); }
  const issuerOk = claims.iss === "https://accounts.google.com" || claims.iss === "accounts.google.com";
  if (!issuerOk || claims.aud !== env.GOOGLE_CLIENT_ID || !(claims.exp > now()) || claims.email_verified !== true || !claims.email) {
    return back("unverified");
  }
  const t = now();
  const email = String(claims.email).toLowerCase();
  if (st.p === "tunnel") {
    if (claims.hd !== env.MEMBER_DOMAIN || !email.endsWith(`@${env.MEMBER_DOMAIN}`)) return back("not-member");
    const note = await signNote(env, { v: 1, purpose: "tunnel", email, hd: claims.hd, given: claims.given_name || "",
                                       family: claims.family_name || "", claim: st.c, aud: st.r, nonce: st.n, iat: t, exp: t + NOTE_TTL });
    return redirect(`${st.r}/api/tunnel/callback?note=${note}`);
  }
  const note = await signNote(env, { v: 1, email, hd: claims.hd || "", aud: st.r, nonce: st.n, iat: t, exp: t + NOTE_TTL });
  return redirect(`${st.r}/login/google/callback?note=${note}`);
}

// --- GO-EUC tunnels ---------------------------------------------------------------------------------------------

class CfError extends Error {}

async function cf(env, method, path, body) {
  const res = await fetch(`${CF_API}${path}`, {
    method, headers: { Authorization: `Bearer ${env.CF_API_TOKEN}`, "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok || data.success === false) {
    const why = (data.errors || []).map((e) => e.message).join("; ") || `HTTP ${res.status}`;
    throw new CfError(`Cloudflare: ${why}`);
  }
  return data.result;
}

// --- Cloudflare Access in front of a tunnel name --------------------------------------------------------------------
const ACCESS_BYPASS_PATHS = ["api/v2", "influx", "telegraf"];  // machines: InfluxDB tokens, Telegraf basic auth
const accessName = (hostname, machines) => `goeuc-tunnel ${hostname}${machines ? " machines" : ""}`;

async function accessApps(env, hostname) {
  const names = new Set([accessName(hostname, false), accessName(hostname, true)]);
  const apps = await cf(env, "GET", `/accounts/${env.CF_ACCOUNT_ID}/access/apps?${new URLSearchParams({ search: `goeuc-tunnel ${hostname}`, per_page: "50" })}`);
  return (apps || []).filter((a) => names.has(a.name));
}

// The Access applications for a tunnel name (kept when they exist): members only, machine paths open. Returns the AUD.
async function ensureAccess(env, hostname) {
  const existing = await accessApps(env, hostname);
  let members = existing.find((a) => a.name === accessName(hostname, false));
  if (!members) {
    members = await cf(env, "POST", `/accounts/${env.CF_ACCOUNT_ID}/access/apps`, {
      name: accessName(hostname, false), type: "self_hosted", domain: hostname, session_duration: "24h",
      app_launcher_visible: false, ...(env.ACCESS_IDP_ID ? { allowed_idps: [env.ACCESS_IDP_ID], auto_redirect_to_identity: true } : {}),
      policies: [{ name: "GO-EUC members", decision: "allow", precedence: 1,
                   include: [{ email_domain: { domain: env.MEMBER_DOMAIN } }] }],
    });
  }
  if (!existing.find((a) => a.name === accessName(hostname, true))) {
    await cf(env, "POST", `/accounts/${env.CF_ACCOUNT_ID}/access/apps`, {
      name: accessName(hostname, true), type: "self_hosted", app_launcher_visible: false,
      destinations: ACCESS_BYPASS_PATHS.map((path) => ({ type: "public", uri: `${hostname}/${path}` })),
      policies: [{ name: "Machines (tokens, basic auth)", decision: "bypass", precedence: 1, include: [{ everyone: {} }] }],
    });
  }
  return members.aud;
}

async function deleteAccess(env, hostname) {
  for (const app of await accessApps(env, hostname).catch(() => [])) {
    await cf(env, "DELETE", `/accounts/${env.CF_ACCOUNT_ID}/access/apps/${app.id}`).catch(() => null);
  }
}

const dnsRecords = (env, query) => cf(env, "GET", `/zones/${env.CF_ZONE_ID}/dns_records?${new URLSearchParams({ per_page: "50", ...query })}`);
const ownerComment = (email) => `goeuc-tunnel ${email}`;

// "José-María" -> "jose-maria": a DNS label from a name (ASCII letters, digits and hyphens).
function label(value) {
  return String(value || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase()
    .replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40).replace(/-+$/, "");
}

// The member's names in order of preference: first name, then with the last name's initial, the last name, a number.
function candidates(note) {
  const first = label(note.given) || label(String(note.email).split("@")[0].split(/[._+]/)[0]);
  const last = label(note.family);
  const list = [first, last && `${first}-${last[0]}`, last && `${first}-${last}`];
  for (let i = 2; i <= 9; i += 1) list.push(`${first}${i}`);
  return [...new Set(list.filter((n) => n && n.length <= 63 && !RESERVED.has(n)))];
}

async function pickName(env, note) {
  for (const name of candidates(note)) {
    const fqdn = `${name}.${env.TUNNEL_DOMAIN}`;
    if ((await dnsRecords(env, { name: fqdn })).length === 0) return fqdn;
  }
  return null;
}

async function deleteTunnel(env, id) {
  await cf(env, "DELETE", `/accounts/${env.CF_ACCOUNT_ID}/cfd_tunnel/${id}/connections`).catch(() => null);
  await cf(env, "DELETE", `/accounts/${env.CF_ACCOUNT_ID}/cfd_tunnel/${id}`).catch(() => null);
}

// POST /tunnel {note, secret}: a tunnel for the member in the note (a new one replaces their old one).
async function createTunnel(request, env) {
  let input;
  try { input = await request.json(); } catch { return json(400, { ok: false, message: "Send JSON: {note, secret}." }); }
  const note = await readNote(env, input && input.note).catch(() => null);
  if (!note || note.v !== 1 || note.purpose !== "tunnel" || note.hd !== env.MEMBER_DOMAIN) {
    return json(403, { ok: false, message: "That sign-in note isn't valid (or took longer than two minutes)." });
  }
  const digest = b64u(await crypto.subtle.digest("SHA-256", enc.encode(String(input.secret || ""))));
  if (digest !== note.claim) return json(403, { ok: false, message: "That sign-in note belongs to another appliance." });

  const comment = ownerComment(note.email);
  const own = (await dnsRecords(env, { type: "CNAME", "comment.exact": comment }))[0];
  const hostname = own ? own.name : await pickName(env, note);
  if (!hostname) return json(409, { ok: false, message: "No free name for you: ask GO-EUC." });

  const tunnel = await cf(env, "POST", `/accounts/${env.CF_ACCOUNT_ID}/cfd_tunnel`,
                          { name: `goeuc-${hostname.split(".")[0]}-${now().toString(36)}`, config_src: "cloudflare" });
  try {
    await cf(env, "PUT", `/accounts/${env.CF_ACCOUNT_ID}/cfd_tunnel/${tunnel.id}/configurations`, { config: {
      ingress: [{ hostname, service: TUNNEL_ORIGIN, originRequest: { noTLSVerify: true } }, { service: "http_status:404" }],
    } });
    const token = await cf(env, "GET", `/accounts/${env.CF_ACCOUNT_ID}/cfd_tunnel/${tunnel.id}/token`);
    // Access first: the name only goes live (DNS) once Cloudflare asks for the members' sign-in.
    const aud = env.ACCESS_TEAM_DOMAIN ? await ensureAccess(env, hostname) : "";
    const record = { type: "CNAME", name: hostname, content: `${tunnel.id}.cfargotunnel.com`, proxied: true, comment };
    if (own) await cf(env, "PATCH", `/zones/${env.CF_ZONE_ID}/dns_records/${own.id}`, record);
    else await cf(env, "POST", `/zones/${env.CF_ZONE_ID}/dns_records`, record);
    // The member's previous tunnel (another appliance, or this one before): its connector stops working.
    const old = own && String(own.content).replace(/\.cfargotunnel\.com$/, "");
    if (old && UUID_RE.test(old) && old !== tunnel.id) await deleteTunnel(env, old);
    return json(200, { ok: true, hostname, token, replaced: Boolean(own),
                       access: aud ? { team: env.ACCESS_TEAM_DOMAIN, aud } : null });
  } catch (err) {
    await deleteTunnel(env, tunnel.id);
    throw err;
  }
}

// POST /tunnel/remove {token}: whoever holds a tunnel's connector token (the appliance running it) can remove it.
async function removeTunnel(request, env) {
  let token = "";
  try { token = String((await request.json()).token || ""); } catch { token = ""; }
  let parsed = null;
  try { parsed = JSON.parse(atob(token)); } catch { parsed = null; }
  if (!parsed || parsed.a !== env.CF_ACCOUNT_ID || !UUID_RE.test(String(parsed.t))) {
    return json(400, { ok: false, message: "That isn't a GO-EUC tunnel token." });
  }
  const current = await cf(env, "GET", `/accounts/${env.CF_ACCOUNT_ID}/cfd_tunnel/${parsed.t}/token`).catch(() => null);
  if (current === null) return json(200, { ok: true, message: "That tunnel no longer exists." });
  const a = enc.encode(String(current));
  const b = enc.encode(token);
  if (a.length !== b.length || !crypto.subtle.timingSafeEqual(a, b)) return json(403, { ok: false, message: "That token doesn't match the tunnel." });
  for (const rec of await dnsRecords(env, { type: "CNAME", content: `${parsed.t}.cfargotunnel.com` })) {
    if (String(rec.comment || "").startsWith("goeuc-tunnel ")) {
      await cf(env, "DELETE", `/zones/${env.CF_ZONE_ID}/dns_records/${rec.id}`);
      await deleteAccess(env, rec.name);
    }
  }
  await deleteTunnel(env, parsed.t);
  return json(200, { ok: true, message: "Removed." });
}

export default {
  async fetch(request, env) {
    const { pathname } = new URL(request.url);
    if (request.method === "POST" && (pathname === "/tunnel" || pathname === "/tunnel/remove")) {
      if (!env.CF_API_TOKEN || !env.CF_ACCOUNT_ID || !env.CF_ZONE_ID) return json(503, { ok: false, message: "GO-EUC tunnels aren't available yet." });
      try {
        return pathname === "/tunnel" ? await createTunnel(request, env) : await removeTunnel(request, env);
      } catch (err) {
        return json(502, { ok: false, message: err instanceof CfError ? err.message : "Something went wrong at the relay." });
      }
    }
    if (request.method !== "GET") return page(405, "Not here.");
    try {
      if (pathname === "/start") return await start(request, env);
      if (pathname === "/callback") return await callback(request, env);
    } catch {
      return page(500, "Something went wrong. Go back to the appliance and try again.");
    }
    return page(200, "This is the sign-in relay for GO-EUC appliances: it only passes Google sign-ins back to the appliance they started on.");
  },
};
