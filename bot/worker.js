// Cloudflare Worker: WhatsApp Cloud API webhook + job store (KV).
// Secrets: WA_TOKEN, WA_PHONE_NUMBER_ID, VERIFY_TOKEN, OWNER_WA (e.g. 919572535952),
//          INGEST_SECRET, GH_TOKEN (optional, for "refresh"), GH_REPO (e.g. ankitkashyap009/job-bot)
// Vars:    GRAPH_VERSION (e.g. v25.0)
// KV:      JOBS

const PAGE = 6;

export default {
  async fetch(req, env, ctx) {
    const url = new URL(req.url);

    // Meta webhook verification
    if (req.method === "GET" && url.pathname === "/webhook") {
      const ok = !!env.VERIFY_TOKEN && url.searchParams.get("hub.mode") === "subscribe" &&
                 url.searchParams.get("hub.verify_token") === env.VERIFY_TOKEN;
      return new Response(ok ? url.searchParams.get("hub.challenge") : "forbidden", { status: ok ? 200 : 403 });
    }

    // Incoming WhatsApp messages
    if (req.method === "POST" && url.pathname === "/webhook") {
      const body = await req.json().catch(() => ({}));
      const msg = body?.entry?.[0]?.changes?.[0]?.value?.messages?.[0];
      if (msg && msg.from === env.OWNER_WA) ctx.waitUntil(handle(msg, env));
      return new Response("ok");                        // always 200 fast so Meta doesn't retry
    }

    // GitHub Actions -> bot
    const authed = !!env.INGEST_SECRET && req.headers.get("X-Ingest-Secret") === env.INGEST_SECRET;
    if (url.pathname === "/seen" && authed) {
      const jobs = await load(env);
      return json({ ids: jobs.map(j => j.job_id) });
    }
    if (req.method === "POST" && url.pathname === "/ingest" && authed) {
      const { jobs: fresh = [] } = await req.json();
      const now = Date.now();
      const all = (await load(env)).filter(j => now - j.added < 21 * 864e5);   // keep 21 days
      const have = new Set(all.map(j => j.job_id));
      for (const j of fresh) if (!have.has(j.job_id)) all.push({ ...j, added: now, sent: false });
      await env.JOBS.put("jobs", JSON.stringify(all.slice(-400)));
      const newOnes = fresh.length;
      // Notify only inside the free 24h customer-service window
      const last = Number(await env.JOBS.get("last_inbound") || 0);
      if (newOnes && now - last < 23 * 36e5) {
        await send(env, `🔔 ${newOnes} new jobs scored. Type *jobs* to see them.`);
      }
      return json({ stored: all.length });
    }
    return new Response("not found", { status: 404 });
  },
};

async function handle(msg, env) {
  await env.JOBS.put("last_inbound", String(Date.now()));
  const cmd = (msg.text?.body || "").trim().toLowerCase();
  const jobs = await load(env);

  if (cmd === "jobs" || cmd === "new") {
    const unsent = rank(jobs.filter(j => !j.sent));
    if (!unsent.length) return send(env, "No new jobs right now. Type *refresh* to search again, or *all* for the best recent ones.");
    const page = unsent.slice(0, PAGE);
    await markSent(env, jobs, page);
    return send(env, format(page, `🧭 ${page.length} of ${unsent.length} new jobs`) +
      (unsent.length > PAGE ? "\n\nType *jobs* again for more." : ""));
  }
  if (cmd === "all" || cmd === "top") {
    const page = rank(jobs).slice(0, 10);
    if (page.length) await markSent(env, jobs, page);
    return send(env, page.length ? format(page, "⭐ Best matches (last 21 days)") : "Nothing stored yet. Type *refresh*.");
  }
  if (cmd === "refresh") {
    if (!env.GH_TOKEN) return send(env, "Refresh isn't configured (GH_TOKEN missing). Searches run 3x a day automatically.");
    const r = await fetch(`https://api.github.com/repos/${env.GH_REPO}/actions/workflows/find-jobs.yml/dispatches`, {
      method: "POST",
      headers: { Authorization: `Bearer ${env.GH_TOKEN}`, Accept: "application/vnd.github+json", "User-Agent": "job-bot" },
      body: JSON.stringify({ ref: "main" }),
    });
    return send(env, r.status === 204 ? "🔎 Searching now. Takes ~15 min; I'll ping you when results land."
                                      : `Couldn't start search (GitHub ${r.status}).`);
  }
  const d = cmd.match(/^(?:details?|d)\s+(\d+)$/);
  if (d) {
    const j = jobs.find(x => x.ref === Number(d[1]));
    if (!j) return send(env, "Unknown job number. Type *jobs* first.");
    return send(env, `*${j.title}* — ${j.company}\n📍 ${j.location}${j.remote ? " (remote)" : ""}\n` +
      `Fit: ${j.fit ?? "?"}/100 · best CV: ${j.best_cv || "?"} · pay ≥50L: ${j.salary_ok}\n` +
      `Why: ${j.why || "-"}\nGaps: ${(j.gaps || []).join("; ") || "-"}\n${j.url}`);
  }
  return send(env, "Commands:\n*jobs* – new matches\n*all* – best of last 21 days\n*d 3* – details for job 3\n*refresh* – search now");
}

function rank(list) {
  const w = { likely: 2, unknown: 1, unlikely: 0 };
  return [...list].sort((a, b) => (w[b.salary_ok] ?? 1) - (w[a.salary_ok] ?? 1) || (b.fit ?? 0) - (a.fit ?? 0));
}

function format(list, header) {
  return header + "\n\n" + list.map(j =>
    `*${j.ref}. ${j.title}* — ${j.company}\n📍 ${j.location}${j.remote ? " · remote" : ""} · Fit ${j.fit ?? "?"} · ${j.best_cv || "-"} · ₹${j.salary_ok === "likely" ? "✓" : "?"}\n${j.url}`
  ).join("\n\n");
}

async function markSent(env, all, page) {
  let next = Number(await env.JOBS.get("next_ref") || 1);
  const ids = new Set(page.map(p => p.job_id));
  for (const j of all) if (ids.has(j.job_id)) {
    j.sent = true;
    if (!j.ref) j.ref = next++;
    page.find(p => p.job_id === j.job_id).ref = j.ref;
  }
  await env.JOBS.put("jobs", JSON.stringify(all));
  await env.JOBS.put("next_ref", String(next));
}

async function load(env) { return JSON.parse(await env.JOBS.get("jobs") || "[]"); }

function json(o) { return new Response(JSON.stringify(o), { headers: { "Content-Type": "application/json" } }); }

async function send(env, text) {
  return fetch(`https://graph.facebook.com/${env.GRAPH_VERSION || "v25.0"}/${env.WA_PHONE_NUMBER_ID}/messages`, {
    method: "POST",
    headers: { Authorization: `Bearer ${env.WA_TOKEN}`, "Content-Type": "application/json" },
    body: JSON.stringify({ messaging_product: "whatsapp", to: env.OWNER_WA, type: "text",
                           text: { body: text.slice(0, 4000), preview_url: false } }),
  });
}
// Cloudflare Worker: WhatsApp Cloud API webhook + job store (KV).
// Secrets: WA_TOKEN, WA_PHONE_NUMBER_ID, VERIFY_TOKEN, OWNER_WA (e.g. 919572535952),
//          INGEST_SECRET, GH_TOKEN (optional, for "refresh"), GH_REPO (e.g. ankitkashyap009/job-bot)
// Vars:    GRAPH_VERSION (e.g. v25.0)
// KV:      JOBS

const PAGE = 6;

export default {
  async fetch(req, env, ctx) {
    const url = new URL(req.url);

    // Meta webhook verification
    if (req.method === "GET" && url.pathname === "/webhook") {
      const ok = url.searchParams.get("hub.mode") === "subscribe" &&
                 url.searchParams.get("hub.verify_token") === env.VERIFY_TOKEN;
      return new Response(ok ? url.searchParams.get("hub.challenge") : "forbidden", { status: ok ? 200 : 403 });
    }

    // Incoming WhatsApp messages
    if (req.method === "POST" && url.pathname === "/webhook") {
      const body = await req.json().catch(() => ({}));
      const msg = body?.entry?.[0]?.changes?.[0]?.value?.messages?.[0];
      if (msg && msg.from === env.OWNER_WA) ctx.waitUntil(handle(msg, env));
      return new Response("ok");                        // always 200 fast so Meta doesn't retry
    }

    // GitHub Actions -> bot
    const authed = req.headers.get("X-Ingest-Secret") === env.INGEST_SECRET;
    if (url.pathname === "/seen" && authed) {
      const jobs = await load(env);
      return json({ ids: jobs.map(j => j.job_id) });
    }
    if (req.method === "POST" && url.pathname === "/ingest" && authed) {
      const { jobs: fresh = [] } = await req.json();
      const now = Date.now();
      const all = (await load(env)).filter(j => now - j.added < 21 * 864e5);   // keep 21 days
      const have = new Set(all.map(j => j.job_id));
      for (const j of fresh) if (!have.has(j.job_id)) all.push({ ...j, added: now, sent: false });
      await env.JOBS.put("jobs", JSON.stringify(all.slice(-400)));
      const newOnes = fresh.length;
      // Notify only inside the free 24h customer-service window
      const last = Number(await env.JOBS.get("last_inbound") || 0);
      if (newOnes && now - last < 23 * 36e5) {
        await send(env, `🔔 ${newOnes} new jobs scored. Type *jobs* to see them.`);
      }
      return json({ stored: all.length });
    }
    return new Response("not found", { status: 404 });
  },
};

async function handle(msg, env) {
  await env.JOBS.put("last_inbound", String(Date.now()));
  const cmd = (msg.text?.body || "").trim().toLowerCase();
  const jobs = await load(env);

  if (cmd === "jobs" || cmd === "new") {
    const unsent = rank(jobs.filter(j => !j.sent));
    if (!unsent.length) return send(env, "No new jobs right now. Type *refresh* to search again, or *all* for the best recent ones.");
    const page = unsent.slice(0, PAGE);
    await markSent(env, jobs, page);
    return send(env, format(page, `🧭 ${page.length} of ${unsent.length} new jobs`) +
      (unsent.length > PAGE ? "\n\nType *jobs* again for more." : ""));
  }
  if (cmd === "all" || cmd === "top") {
    const page = rank(jobs).slice(0, 10);
    if (page.length) await markSent(env, jobs, page);
    return send(env, page.length ? format(page, "⭐ Best matches (last 21 days)") : "Nothing stored yet. Type *refresh*.");
  }
  if (cmd === "refresh") {
    if (!env.GH_TOKEN) return send(env, "Refresh isn't configured (GH_TOKEN missing). Searches run 3x a day automatically.");
    const r = await fetch(`https://api.github.com/repos/${env.GH_REPO}/actions/workflows/find-jobs.yml/dispatches`, {
      method: "POST",
      headers: { Authorization: `Bearer ${env.GH_TOKEN}`, Accept: "application/vnd.github+json", "User-Agent": "job-bot" },
      body: JSON.stringify({ ref: "main" }),
    });
    return send(env, r.status === 204 ? "🔎 Searching now. Takes ~15 min; I'll ping you when results land."
                                      : `Couldn't start search (GitHub ${r.status}).`);
  }
  const d = cmd.match(/^(?:details?|d)\s+(\d+)$/);
  if (d) {
    const j = jobs.find(x => x.ref === Number(d[1]));
    if (!j) return send(env, "Unknown job number. Type *jobs* first.");
    return send(env, `*${j.title}* — ${j.company}\n📍 ${j.location}${j.remote ? " (remote)" : ""}\n` +
      `Fit: ${j.fit ?? "?"}/100 · best CV: ${j.best_cv || "?"} · pay ≥50L: ${j.salary_ok}\n` +
      `Why: ${j.why || "-"}\nGaps: ${(j.gaps || []).join("; ") || "-"}\n${j.url}`);
  }
  return send(env, "Commands:\n*jobs* – new matches\n*all* – best of last 21 days\n*d 3* – details for job 3\n*refresh* – search now");
}

function rank(list) {
  const w = { likely: 2, unknown: 1, unlikely: 0 };
  return [...list].sort((a, b) => (w[b.salary_ok] ?? 1) - (w[a.salary_ok] ?? 1) || (b.fit ?? 0) - (a.fit ?? 0));
}

function format(list, header) {
  return header + "\n\n" + list.map(j =>
    `*${j.ref}. ${j.title}* — ${j.company}\n📍 ${j.location}${j.remote ? " · remote" : ""} · Fit ${j.fit ?? "?"} · ${j.best_cv || "-"} · ₹${j.salary_ok === "likely" ? "✓" : "?"}\n${j.url}`
  ).join("\n\n");
}

async function markSent(env, all, page) {
  let next = Number(await env.JOBS.get("next_ref") || 1);
  const ids = new Set(page.map(p => p.job_id));
  for (const j of all) if (ids.has(j.job_id)) {
    j.sent = true;
    if (!j.ref) j.ref = next++;
    page.find(p => p.job_id === j.job_id).ref = j.ref;
  }
  await env.JOBS.put("jobs", JSON.stringify(all));
  await env.JOBS.put("next_ref", String(next));
}

async function load(env) { return JSON.parse(await env.JOBS.get("jobs") || "[]"); }

function json(o) { return new Response(JSON.stringify(o), { headers: { "Content-Type": "application/json" } }); }

async function send(env, text) {
  return fetch(`https://graph.facebook.com/${env.GRAPH_VERSION || "v25.0"}/${env.WA_PHONE_NUMBER_ID}/messages`, {
    method: "POST",
    headers: { Authorization: `Bearer ${env.WA_TOKEN}`, "Content-Type": "application/json" },
    body: JSON.stringify({ messaging_product: "whatsapp", to: env.OWNER_WA, type: "text",
                           text: { body: text.slice(0, 4000), preview_url: false } }),
  });
}
