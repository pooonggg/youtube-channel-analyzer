// Viewer-status & filter-prefs store for the YouTube library site (Cloudflare Worker + KV, free tier).
//   GET  /status  -> {"v":1,"items":{videoId:{"s":status|null,"t":epoch_ms}},"prefs":{"data":{...},"t":epoch_ms}|null}
//   PUT  /status  -> merges items per clip + prefs by newest "t". Needs Authorization: Bearer <WRITE_KEY>
// WRITE_KEY is a Worker secret (never in the repo). Only the site's origin may call it from a browser.
const ORIGINS = new Set(["https://pooonggg.github.io"]);
const ID_RE = /^[A-Za-z0-9_-]{11}$/;
const STATUSES = new Set(["watched", "interested", "not_interested"]);
const KV_KEY = "status";
const MAX_BODY = 200_000;
const MAX_PREFS = 10_000;

function corsHeaders(req) {
  const h = {
    Vary: "Origin",
    "Access-Control-Allow-Methods": "GET, PUT, OPTIONS",
    "Access-Control-Allow-Headers": "Authorization, Content-Type",
    "Access-Control-Max-Age": "86400",
  };
  const origin = req.headers.get("Origin");
  if (origin && ORIGINS.has(origin)) h["Access-Control-Allow-Origin"] = origin;
  return h;
}

function reply(req, body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", "Cache-Control": "no-store", ...corsHeaders(req) },
  });
}

function sameSecret(a, b) {
  const x = new TextEncoder().encode(a), y = new TextEncoder().encode(b);
  if (x.length !== y.length) return false;
  let diff = 0;
  for (let i = 0; i < x.length; i++) diff |= x[i] ^ y[i];
  return diff === 0;
}

async function load(env) {
  const raw = await env.STATUS.get(KV_KEY);
  try {
    const parsed = raw ? JSON.parse(raw) : {};
    return {
      items: (parsed && typeof parsed.items === "object" && parsed.items) || {},
      prefs: (parsed && typeof parsed.prefs === "object" && parsed.prefs) || null,
    };
  } catch {
    return { items: {}, prefs: null };
  }
}

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: corsHeaders(req) });
    if (url.pathname !== "/status") return reply(req, { error: "not found" }, 404);

    if (req.method === "GET") {
      const { items, prefs } = await load(env);
      return reply(req, { v: 1, items, prefs });
    }

    if (req.method === "PUT") {
      const auth = (req.headers.get("Authorization") || "").replace(/^Bearer\s+/i, "");
      if (!env.WRITE_KEY || !auth || !sameSecret(auth, env.WRITE_KEY)) return reply(req, { error: "unauthorized" }, 401);
      const text = await req.text();
      if (text.length > MAX_BODY) return reply(req, { error: "too large" }, 413);
      let body;
      try { body = JSON.parse(text); } catch { return reply(req, { error: "bad json" }, 400); }
      if (!body || typeof body !== "object") return reply(req, { error: "bad body" }, 400);

      const hasItems = body.items !== undefined;
      const hasPrefs = body.prefs !== undefined && body.prefs !== null;
      if (!hasItems && !hasPrefs) return reply(req, { error: "bad payload" }, 400);

      const stored = await load(env);
      const items = stored.items;
      let prefs = stored.prefs;

      if (hasItems) {
        if (!body.items || typeof body.items !== "object" || Array.isArray(body.items)) {
          return reply(req, { error: "bad items" }, 400);
        }
        for (const [id, v] of Object.entries(body.items)) {
          const s = v && v.s, t = v && v.t;
          if (!ID_RE.test(id) || !(s === null || STATUSES.has(s)) || typeof t !== "number" || !isFinite(t)) {
            return reply(req, { error: "bad item " + id }, 400);
          }
          const cur = items[id];
          if (!cur || t > cur.t) items[id] = { s, t };   // newest press wins, per clip
        }
        if (Object.keys(items).length > 5000) return reply(req, { error: "too many items" }, 413);
      }

      if (hasPrefs) {
        const p = body.prefs;
        if (!p || typeof p !== "object" || !p.data || typeof p.data !== "object" || Array.isArray(p.data)
            || typeof p.t !== "number" || !isFinite(p.t)) {
          return reply(req, { error: "bad prefs" }, 400);
        }
        if (JSON.stringify(p.data).length > MAX_PREFS) return reply(req, { error: "prefs too large" }, 413);
        if (!prefs || typeof prefs.t !== "number" || p.t > prefs.t) {
          prefs = { data: p.data, t: p.t };
        }
      }

      await env.STATUS.put(KV_KEY, JSON.stringify({ v: 1, items, prefs }));
      return reply(req, { v: 1, items, prefs });
    }
    return reply(req, { error: "method not allowed" }, 405);
  },
};
