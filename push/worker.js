// CrazyBuild alerts server (a Cloudflare Worker).
//
// It only remembers two things for each phone that turned alerts on:
//   - the phone's push address (so a notification can reach it)
//   - the slips that phone is tracking (so the updater knows what to check)
// The updater (notify.py, run by GitHub every 10-30 minutes) asks for that list
// and sends the notifications. This server makes its own push keys the first
// time it runs and keeps them in its storage.
//
// Open to the app:     GET /vapid (public key), POST /sync, POST /off
// Updater only (AUTH): GET /devices, GET /keys, POST /drop
// Status:              GET /timer (when the 10-minute timer last started an update)
//
// The 10-minute timer: GitHub's own schedule often runs only every ~2 hours, so
// this server starts the "Update data and publish" workflow itself: every 10
// minutes during game windows, every 30 minutes otherwise. It needs the
// GH_DISPATCH_TOKEN GitHub secret (see README); without it the timer does nothing.

const MAX_BODY = 60_000;              // one phone's slips, as text
const KEEP_DAYS = 60;                 // a phone that stops syncing is forgotten after this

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
