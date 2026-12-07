// CrazyBuild alerts server (a Cloudflare Worker).
//
// It only remembers two things for each phone that turned alerts on:
//   - the phone's push address (so a notification can reach it)
//   - the slips that phone is tracking (so the updater knows what to check)
// The updater (notify.py, run by GitHub every 10-30 minutes) asks for that list
// and sends the notifications. This server makes its own push keys the first
// time it runs and keeps them in its storage.
//
// Profiles (Sign in with Google): the app sends Google's sign-in pass to
// POST /auth, this server checks it with Google's public keys and hands back a
// 60-day session. With that session, GET /me and POST /me read and merge that
// person's slips and profile, so they follow them to every device. Nothing is
// kept but Google's account number for them, their name and their CrazyBuild data.
//
// Open to the app:     GET /vapid (public key), POST /sync, POST /off,
//                      POST /auth, GET /me, POST /me, POST /me/delete
// Updater only (AUTH): GET /devices, GET /keys, POST /drop
// Status:              GET /timer (when the 10-minute timer last started an update)
//
// The 10-minute timer: GitHub's own schedule often runs only every ~2 hours, so
// this server starts the "Update data and publish" workflow itself: every 10
// minutes during game windows, every 30 minutes otherwise. It needs the
// GH_DISPATCH_TOKEN GitHub secret (see README); without it the timer does nothing.

const MAX_BODY = 60_000;              // one phone's slips, as text
const KEEP_DAYS = 60;                 // a phone that stops syncing is forgotten after this
const MAX_PROFILE = 2_000_000;        // one person's whole slip history, as text
const SESSION_DAYS = 60;              // stay signed in this long on each device

export default {
  async scheduled(event, env, ctx) {
    if (!env.GH_TOKEN || !env.GH_REPO) return;
    const t = new Date(event.scheduledTime);
    const h = t.getUTCHours(), m = t.getUTCMinutes(), day = t.getUTCDay();
    // Game windows (UTC): every night 0-7 (NBA, TNF/MNF, late Sunday), plus
    // Saturday and Sunday from 17:00 (NFL afternoons, NBA weekend games)
    const games = h < 7 || ((day === 0 || day === 6) && h >= 17);
    if (!games && m % 30 >= 10) return;               // quiet hours: only the :00 and :30 ticks
    let status = 0, note = "";
    try {
      const res = await fetch(`https://api.github.com/repos/${env.GH_REPO}/actions/workflows/publish.yml/dispatches`, {
        method: "POST",
        headers: {
          "Authorization": "Bearer " + env.GH_TOKEN,
          "Accept": "application/vnd.github+json",
          "User-Agent": "crazybuild-alerts",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ ref: "main" }),
      });
      status = res.status;
      if (!res.ok) note = (await res.text()).slice(0, 200);
    } catch (err) {
      note = String(err && err.message || err).slice(0, 200);
    }
    await env.KV.put("timer", JSON.stringify({ at: new Date().toISOString(), status, ok: status === 204, note }));
  },

  async fetch(req, env) {
    const url = new URL(req.url);
    const cors = {
      "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
      "Access-Control-Allow-Headers": "Content-Type, Authorization",
    };
    const json = (obj, status = 200) =>
      new Response(JSON.stringify(obj), { status, headers: { ...cors, "Content-Type": "application/json" } });
    if (req.method === "OPTIONS") return new Response(null, { headers: cors });

    try {
      // ---------- for the app ----------
      if (url.pathname === "/vapid") return json({ publicKey: (await keys(env)).publicKey });

      if (url.pathname === "/timer") return json({ on: !!env.GH_TOKEN, last: await env.KV.get("timer", "json") });

      if (url.pathname === "/sync" && req.method === "POST") {
        const text = await req.text();
        if (text.length > MAX_BODY) return json({ error: "too big" }, 413);
        const b = JSON.parse(text);
        if (!validId(b.id) || !b.sub || !/^https:\/\//.test(b.sub.endpoint || "") || !b.sub.keys) return json({ error: "bad request" }, 400);
        const record = {
          sub: { endpoint: b.sub.endpoint, keys: { p256dh: String(b.sub.keys.p256dh || ""), auth: String(b.sub.keys.auth || "") } },
          prefs: b.prefs || {},
          slips: Array.isArray(b.slips) ? b.slips.slice(0, 40) : [],
          tz: typeof b.tz === "string" ? b.tz.slice(0, 40) : "",
          at: Date.now(),
        };
        await env.KV.put("dev:" + b.id, JSON.stringify(record), { expirationTtl: KEEP_DAYS * 86400 });
        return json({ ok: true });
      }

      // the app reports errors it hits on someone's phone (kept 3 days, read by the updater)
      if (url.pathname === "/log" && req.method === "POST") {
        const text = (await req.text()).slice(0, 2000);
        await env.KV.put(`log:${Date.now()}:${Math.random().toString(36).slice(2, 8)}`, text, { expirationTtl: 3 * 86400 });
        return json({ ok: true });
      }

      // ---------- profiles ----------
      if (url.pathname === "/auth" && req.method === "POST") {
        if (!env.GOOGLE_CLIENT_ID) return json({ error: "sign-in isn't set up yet" }, 503);
        const b = await req.json();
        const g = await checkGoogle(String(b.credential || ""), env);
        if (!g) return json({ error: "Google sign-in didn't check out" }, 401);
        const user = { name: String(g.name || g.given_name || "").slice(0, 40), picture: String(g.picture || "").slice(0, 300) };
        const doc = (await env.KV.get("user:" + g.sub, "json")) || { tracked: [], deleted: {}, me: null, meAt: 0 };
        doc.user = user; doc.seen = Date.now();
        await env.KV.put("user:" + g.sub, JSON.stringify(doc));
        return json({ session: await makeSession(g.sub, env), user });
      }

      if (url.pathname === "/me" || url.pathname === "/me/delete") {
        const sub = await readSession(req.headers.get("Authorization"), env);
        if (!sub) return json({ error: "signed out" }, 401);
        const key = "user:" + sub;
        if (url.pathname === "/me/delete" && req.method === "POST") { await env.KV.delete(key); return json({ ok: true }); }
        const doc = (await env.KV.get(key, "json")) || { tracked: [], deleted: {}, me: null, meAt: 0 };
        if (req.method === "POST") {
          const text = await req.text();
          if (text.length > MAX_PROFILE) return json({ error: "too big" }, 413);
          const merged = mergeProfile(doc, JSON.parse(text));
          merged.user = doc.user; merged.seen = doc.seen;
          // only write when something changed (the free plan allows ~1,000 writes a day)
          const same = ["tracked", "deleted", "me", "meAt"].every(k => JSON.stringify(merged[k] ?? null) === JSON.stringify(doc[k] ?? null));
          if (!same) await env.KV.put(key, JSON.stringify(merged));
          return json(merged);
        }
        return json(doc);
      }

      if (url.pathname === "/off" && req.method === "POST") {
        const b = await req.json();
        if (validId(b.id)) await env.KV.delete("dev:" + b.id);
        return json({ ok: true });
      }

      // ---------- for the updater only ----------
      if (!env.AUTH || req.headers.get("Authorization") !== "Bearer " + env.AUTH) return json({ error: "not allowed" }, 401);

      if (url.pathname === "/keys") return json(await keys(env));

      if (url.pathname === "/devices") {
        const out = [];
        let cursor;
        do {
          const page = await env.KV.list({ prefix: "dev:", cursor });
          for (const k of page.keys) {
            const v = await env.KV.get(k.name, "json");
            if (v) out.push({ id: k.name.slice(4), ...v });
          }
          cursor = page.list_complete ? null : page.cursor;
        } while (cursor);
        return json({ devices: out });
      }

      if (url.pathname === "/logs") {
        const page = await env.KV.list({ prefix: "log:", limit: 50 });
        const out = [];
        for (const k of page.keys) { out.push({ key: k.name, text: await env.KV.get(k.name) }); await env.KV.delete(k.name); }
        return json({ logs: out });
      }

      if (url.pathname === "/drop" && req.method === "POST") {
        const b = await req.json();
        for (const id of (b.ids || []).filter(validId)) await env.KV.delete("dev:" + id);
        return json({ ok: true });
      }

      return json({ error: "not found" }, 404);
    } catch (err) {
      return json({ error: String(err && err.message || err).slice(0, 200) }, 500);
    }
  },
};

const validId = id => typeof id === "string" && /^[A-Za-z0-9_-]{8,64}$/.test(id);

const b64url = bytes => btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

// ---------- Sign in with Google ----------
const fromB64url = s => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((s.length + 3) % 4)), c => c.charCodeAt(0));
const enc = s => new TextEncoder().encode(s);
let googleKeys = null, googleKeysAt = 0;

// Checks Google's sign-in pass (an ID token): signed by Google, made for this
// app, not expired. Returns who it is, or null.
async function checkGoogle(token, env) {
  const parts = token.split(".");
  if (parts.length !== 3) return null;
  let head, body;
  try { head = JSON.parse(new TextDecoder().decode(fromB64url(parts[0]))); body = JSON.parse(new TextDecoder().decode(fromB64url(parts[1]))); }
  catch { return null; }
  if (head.alg !== "RS256" || !head.kid) return null;
  if (!googleKeys || Date.now() - googleKeysAt > 3600e3 || !googleKeys.some(k => k.kid === head.kid)) {
    const r = await fetch("https://www.googleapis.com/oauth2/v3/certs");
    if (!r.ok) return null;
    googleKeys = (await r.json()).keys || []; googleKeysAt = Date.now();
  }
  const jwk = googleKeys.find(k => k.kid === head.kid);
  if (!jwk) return null;
  const key = await crypto.subtle.importKey("jwk", jwk, { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["verify"]);
  const ok = await crypto.subtle.verify("RSASSA-PKCS1-v1_5", key, fromB64url(parts[2]), enc(parts[0] + "." + parts[1]));
  if (!ok) return null;
  if (!["accounts.google.com", "https://accounts.google.com"].includes(body.iss)) return null;
  if (body.aud !== env.GOOGLE_CLIENT_ID) return null;
  if (!body.sub || !(body.exp * 1000 > Date.now())) return null;
  return body;
}

// Our own session: "who + when it runs out", signed with a key only this server has
async function sessionKey(env) {
  return crypto.subtle.importKey("raw", enc("crazybuild-session:" + env.AUTH), { name: "HMAC", hash: "SHA-256" }, false, ["sign", "verify"]);
}
async function makeSession(sub, env) {
  const part = b64url(enc(JSON.stringify({ sub, exp: Date.now() + SESSION_DAYS * 86400e3 })));
  const sig = new Uint8Array(await crypto.subtle.sign("HMAC", await sessionKey(env), enc(part)));
  return part + "." + b64url(sig);
}
async function readSession(header, env) {
  const m = /^Bearer ([\w-]+)\.([\w-]+)$/.exec(header || "");
  if (!m || !env.AUTH) return null;
  let ok = false;
  try { ok = await crypto.subtle.verify("HMAC", await sessionKey(env), fromB64url(m[2]), enc(m[1])); } catch { ok = false; }
  if (!ok) return null;
  try {
    const s = JSON.parse(new TextDecoder().decode(fromB64url(m[1])));
    return s.exp > Date.now() && typeof s.sub === "string" ? s.sub : null;
  } catch { return null; }
}

// Two copies of someone's data (this server's + a device's) -> one.
// Same rules as the app's mergeProfile: a slip deleted anywhere stays deleted,
// a leg's result is kept from whichever copy settled it, the newer profile wins.
function mergeProfile(a, b) {
  a = a || {}; b = b || {};
  const now = Date.now(), deleted = {};
  for (const d of [a.deleted, b.deleted]) for (const [id, t] of Object.entries(d && typeof d === "object" ? d : {}))
    if (typeof t === "number" && now - t < 180 * 86400e3) deleted[id] = Math.max(deleted[id] || 0, t);
  const ok = t => t && typeof t === "object" && typeof t.id === "string" && Array.isArray(t.legs);
  const byId = new Map();
  for (const list of [a.tracked, b.tracked]) for (const t of (Array.isArray(list) ? list : []).filter(ok)) {
    if (deleted[t.id]) continue;
    const have = byId.get(t.id);
    if (!have) { byId.set(t.id, t); continue; }
    const [base, other] = (t.upd || 0) > (have.upd || 0) ? [t, have] : [have, t];
    const legs = base.legs.map((l, i) => {
      const o = other.legs[i];
      if (!o || o.id !== l.id) return l;
      return { ...l, result: l.result || o.result, week: l.week ?? o.week };
    });
    byId.set(t.id, { ...base, legs });
  }
  const tracked = [...byId.values()].sort((x, y) => (y.created || 0) - (x.created || 0)).slice(0, 2000);
  const newer = (b.meAt || 0) > (a.meAt || 0) ? b : a;
  return { tracked, deleted, me: newer.me || a.me || b.me || null, meAt: Math.max(a.meAt || 0, b.meAt || 0) };
}

// The push keys (VAPID): made once, then kept in storage
async function keys(env) {
  const saved = await env.KV.get("vapid", "json");
  if (saved) return saved;
  const pair = await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"]);
  const pub = new Uint8Array(await crypto.subtle.exportKey("raw", pair.publicKey));
  const jwk = await crypto.subtle.exportKey("jwk", pair.privateKey);
  const k = { publicKey: b64url(pub), privateKey: jwk.d };
  await env.KV.put("vapid", JSON.stringify(k));
  return k;
}
