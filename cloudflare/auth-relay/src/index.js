// GO-EUC sign-in relay (Cloudflare Worker): one fixed Google OAuth callback for every appliance, wherever it runs
// (private IP, lab host name). The appliance sends the browser to /start with its own address and a one-time code;
// Google returns to /callback here; the relay sends the browser back to the appliance with a short signed note
// ("this browser is name@example.com, for that appliance and that code"). The appliance checks the note with the
// relay's public key and its own allow-list. The relay stores and logs nothing.
const NOTE_TTL = 120;   // seconds the note is valid
const STATE_TTL = 600;  // seconds for the round trip through Google
const GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth";
const GOOGLE_TOKEN = "https://oauth2.googleapis.com/token";
const NONCE_RE = /^[A-Za-z0-9_-]{22,64}$/;
const enc = new TextEncoder();
const dec = new TextDecoder();

const b64u = (bytes) => btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const fromB64u = (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (s.length % 4)) % 4)), (c) => c.charCodeAt(0));
const fromB64 = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));
const now = () => Math.floor(Date.now() / 1000);

const HEADERS = { "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff" };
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

async function start(request, env) {
  const url = new URL(request.url);
  const origin = applianceOrigin(url.searchParams.get("return"));
  const nonce = url.searchParams.get("nonce") || "";
  if (!origin || !NONCE_RE.test(nonce)) return page(400, "This link didn't come from a GO-EUC appliance's sign-in page.");
  const state = await signState(env, { r: origin, n: nonce, exp: now() + STATE_TTL });
  const q = new URLSearchParams({
    client_id: env.GOOGLE_CLIENT_ID, redirect_uri: `${url.origin}/callback`, response_type: "code",
    scope: "openid email", state, prompt: "select_account", access_type: "online",
  });
  return redirect(`${GOOGLE_AUTH}?${q}`);
}

async function callback(request, env) {
  const url = new URL(request.url);
  const st = await readState(env, url.searchParams.get("state")).catch(() => null);
  if (!st) return page(400, "This sign-in took too long or didn't start here. Go back to the appliance and try again.");
  const back = (why) => redirect(`${st.r}/login?google=failed&why=${encodeURIComponent(why)}`);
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
  const note = await signNote(env, { v: 1, email: String(claims.email).toLowerCase(), hd: claims.hd || "",
                                     aud: st.r, nonce: st.n, iat: t, exp: t + NOTE_TTL });
  return redirect(`${st.r}/login/google/callback?note=${note}`);
}

export default {
  async fetch(request, env) {
    if (request.method !== "GET") return page(405, "Not here.");
    const { pathname } = new URL(request.url);
    try {
      if (pathname === "/start") return await start(request, env);
      if (pathname === "/callback") return await callback(request, env);
    } catch {
      return page(500, "Something went wrong. Go back to the appliance and try again.");
    }
    return page(200, "This is the sign-in relay for GO-EUC appliances: it only passes Google sign-ins back to the appliance they started on.");
  },
};
