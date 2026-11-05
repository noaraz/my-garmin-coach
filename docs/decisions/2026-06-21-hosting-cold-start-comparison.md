# Hosting & Cold-Start Options — Comparison & Decision Record

**Date:** 2026-06-21
**Status:** Superseded / Implemented via Hybrid Mini PC + Cloudflare Worker Failover (`docs/superpowers/specs/2026-10-21-minipc-cloudflare-failover-design.md`)
**Author:** brainstorming session (Noa + Claude)

## Why this doc exists

The Render free-tier **cold start** (~50s to wake the app after it scales to zero) is
annoying. We explored how to fix it — including "move to Cloudflare" — under a hard
**$0/month** constraint. This document captures the full comparison so that whatever we
choose now, a future change is an informed decision rather than a re-investigation.

---

## Problem statement

- Render free-tier web services **spin down after 15 min of no inbound traffic**.
- Waking them takes **~30–50s**, during which a loading page is shown.
- Because our frontend and backend are a **single fused container** (FastAPI serves the
  built React from `./static`), the cold start blocks the **entire app** — not just the
  API. For ~50s nothing loads at all.

### Hard constraint
- **$0/month.** No paid plans, no card-on-file billing. (Free tiers with a card used only
  for identity verification are acceptable; recurring charges are not.)

---

## Current architecture (as of 2026-06-21)

| Layer | Setup |
|---|---|
| Compute | **Render free tier**, one Docker web service (`Dockerfile.prod`) |
| App shape | **Single image** — FastAPI serves API *and* the built React SPA (`StaticFiles` + catch-all → `index.html`, `app.py:100-112`) |
| Database | **Neon Postgres** free tier (external managed Postgres; Render free has no persistent disk) |
| Prod URL | `https://garmincoach.onrender.com` (clean — no number/region) |
| Previews | Native Render PR previews (`render.yaml` `previews: generation: manual`) + per-PR isolated **Neon branch** via `.github/workflows/preview-db-isolation.yml` |
| CI | GitHub Actions |

---

## Root cause

Two independent scale-to-zero behaviors:

1. **Render** scales the container to zero after 15 min idle → ~50s wake. **This is the
   real pain.**
2. **Neon** also scales to zero, but recovers in **~1s** on the first query — negligible.

So the target is Render's cold start specifically.

---

## The core tension: the "free + easy + zero cold start" trinity

You can pick **two**. Scale-to-zero *is how* these platforms are free; eliminating it
costs either money or ops work.

- **Free + scale-to-zero** (Render, Cloud Run, Koyeb, Fly auto-stop): always has a cold
  start. Differs only in *how fast* the wake is.
- **Free + always-on**: essentially only Oracle Always Free (a self-managed VM) — most
  ops work, least "easy."
- **Cheap + always-on**: ~$5–9/mo (Render Starter, Cloud SQL, Fly machine) — violates $0.

---

## Why "move the backend to Cloudflare" does **not** work

Cloudflare's free compute is **Workers**, which is **not a general Python runtime**. Our
backend depends on native libraries that won't run on Workers:
`asyncpg`, `bcrypt`/passlib, `garminconnect` + `curl_cffi`, `python-jose`.

- Cloudflare **Containers** could run it, but they cost money (and also have cold starts
  on lower tiers).
- Cloudflare **Pages** *can* host the React frontend for free — but that requires
  splitting the fused image (optional, see "Split frontend" below).

**Conclusion:** Cloudflare cannot host our Python backend for $0. Its only $0 roles are:
(a) a **cron warmer** (Worker cron trigger pinging `/health`), and/or (b) a **static
frontend host** (Pages) if we split.

---

## Options evaluated

### Option A — Render + keep-alive warmer  ⭐ recommended (least effort, keeps everything we like)

Keep everything as-is. Add a free external cron that pings `/api/v1/health` every ~10 min
during active hours so Render never scales to zero.

- **Cold start:** effectively eliminated during warm hours.
- **Effort:** ~30 min, **no migration, no code changes** (the `/health` endpoint already
  exists and is a no-op `{"status":"ok"}`).
- **Cost:** $0.
- **Previews:** untouched — keep working exactly as today.
- **URL:** unchanged — `garmincoach.onrender.com` (clean).
- **Downside:** it's a workaround; you maintain a small cron job.

**Free-tier safety (critical):** Render grants **750 instance-hours/month per *workspace*
** (shared across *all* free services, incl. previews). Exhausting it **suspends all free
services until the 1st of next month** (never a charge — free tier has no billing).

| Warmer schedule | Hours/month | Verdict |
|---|---|---|
| 24/7 | ~730 | ⚠️ under 750 but **zero margin** — one preview tips you over |
| **05:00–23:00 (18h/day)** | ~547 | ✅ safe, ~200h headroom for previews |
| 06:45–23:00 (~16h/day) | ~490 | ✅ safe |

**Trigger choice:**
- **cron-job.org** — recommended. Schedule in **local timezone**, handles **DST**
  automatically. Easiest for a fixed wall-clock start (e.g. 05:00).
- **Cloudflare Worker cron** — free, fits "use Cloudflare," but **UTC only, no DST** —
  you'd manually adjust twice a year. More annoying for a 5am-local target.
- **UptimeRobot** — free, 5-min min interval, doubles as uptime alerting.
- **GitHub Actions cron** — unreliable for short intervals (often delayed 5–15 min). Avoid.

**Scheduling notes:**
- Ping interval **< 15 min** (10 min gives margin).
- Start the first ping **~10–15 min before** you want it hot (e.g. **04:45** for a 5am
  start), because the first request after overnight sleep still pays the ~1-min wake.
- Point at the no-op `/health` only. **Do NOT** add a DB-touching `/health/db` to keep
  Neon warm — that would burn Neon's own free compute-hours budget. Let Neon wake
  naturally (~1s) on the first real query.

---

### Option B — Migrate to Google Cloud Run (no hack, near-zero cold start)

Deploy the **same single Docker image** to Cloud Run (no splitting — frontend+backend move
together automatically since they're already one image). Keep Neon as the DB.

- **Cold start:** **~0.5–2s** for a Python container (vs Render's 50s) — small enough to
  stop noticing. No warmer/cron needed.
- **Effort:** ~half day migration + preview-pipeline rewrite.
- **Cost:** $0 within free tier (2M requests/mo, 360k GB-s, 180k vCPU-s) — easily enough
  for a personal app. Requires a GCP account (card for identity verification, no charges
  at this scale).
- **Database:** **keep Neon unchanged** — Cloud Run is stateless, has no DB. `DATABASE_URL`
  (asyncpg + `ssl=require`), alembic, and per-PR Neon branching all work as-is.
  (Google's own **Cloud SQL has no free tier**, ~$7–9/mo → rejected. Firestore = NoSQL
  rewrite → rejected.)
- **Previews:** **not turnkey.** Google publishes a reference implementation
  ([GoogleCloudPlatform/devrel-demos → app-dev/cloud-run-deployment-previews](https://github.com/GoogleCloudPlatform/devrel-demos/tree/main/app-dev/cloud-run-deployment-previews))
  using **tagged revisions deployed with `--no-traffic`** → per-PR URL `pr-N---...run.app`
  + a PR bot comment. The demo uses **Cloud Build**, but we can stay in **GitHub Actions**:
  - **Keep** the existing Neon create-branch step (platform-agnostic).
  - **Swap** the "trigger Render preview" step for `google-github-actions/deploy-cloudrun`
    with `tag: pr-${N}` + `no_traffic: true` + `env_vars: DATABASE_URL=<neon branch url>`.
  - **Keep** the PR-comment step; add a teardown step to delete the tagged revision + Neon
    branch on PR close.
  - One-time setup: Workload Identity (or SA key secret) + Artifact Registry.
  - Estimate: a few hours of CI plumbing.
- **URL:** default is `https://garmincoach-<project-number>.<region>.run.app` —
  **uglier than Render** (has number + region). Stable across deploys. You can't pick an
  arbitrary short run.app name. Free aliases without buying a domain:
  - Cloudflare Worker/Pages free subdomain reverse-proxy → `garmincoach.<account>.workers.dev`
  - DuckDNS `garmincoach.duckdns.org` (Cloud Run domain mapping + verification is fiddly)
  - eu.org / is-a.dev (slow approval, usage restrictions)
  - Buy a domain (~$10/yr) — cleanest but not strictly $0.
  - Any alias must be registered in **Google OAuth authorized origins / redirect URIs**.

---

### Option C — Oracle Cloud Always Free VM (truly zero cold start)

A genuinely always-on free VM (ARM Ampere). No cold start, ever, free forever.

- **Cold start:** none.
- **Effort:** **highest** — self-managed VM (SSH, Docker, reverse proxy, TLS certs,
  deploy pipeline, OS patching). Oracle may reclaim idle Always-Free resources; card
  required at signup.
- **Verdict:** the only real zero-cold-start $0 option, but the *least* "easy." Only worth
  it if always-on with full control becomes a hard requirement.

---

### Rejected options

| Platform | Why rejected |
|---|---|
| **Fly.io** | Free tier **killed in 2024**; pay-as-you-go (~$1–2/mo). Not $0. |
| **Railway** | Trial credits then paid. Not $0. |
| **Koyeb** | Free but scales to zero after 1h idle (cold start remains); tiny 0.1 vCPU/512MB. No clear win over Render+warmer. |
| **Cloud SQL** | Google's managed Postgres — no free tier (~$7–9/mo). |
| **Cloudflare Workers (backend)** | Can't run our native-dependency Python stack. |
| **Split frontend → Cloudflare Pages** | Possible $0 improvement (instant shell, only API hits cold backend) but requires splitting the fused image + CORS + separate deploy. Optional future optimization, not a primary path. |

---

## Side-by-side

| Dimension | A: Render + warmer ⭐ | B: Cloud Run | C: Oracle Always Free |
|---|---|---|---|
| Cold start | hidden during warm hours | ~0.5–2s, no hack | none |
| Ongoing maintenance | a cron warmer | none | OS/VM upkeep |
| Migration effort | ~30 min | ~half day + preview rewrite | high |
| Cost | $0 | $0 | $0 |
| Previews | ✅ native, working incl. Neon isolation | ⚠️ reference exists + port Neon step (~hrs) | DIY |
| Prod URL | ✅ `garmincoach.onrender.com` (clean) | ugly default; clean needs workaround | whatever you set up |
| Database | Neon (unchanged) | Neon (unchanged) | self-host or Neon |
| Main downside | small cron hack | uglier URL, preview rewrite, more effort | most ops work |

---

## Recommendation (as of 2026-06-21)

**Option A — Render + time-bounded warmer.**

Rationale: it solves the actual problem (cold start) for ~30 min of work and $0, while
preserving the three things that already work well and that the alternatives degrade —
**clean URL**, **native previews with Neon isolation**, and **near-zero migration risk**.
Cloud Run's only advantage is "no hack," which doesn't outweigh losing the clean URL and
rebuilding the preview pipeline for a personal app.

**Concrete Option A config:**
- Trigger: **cron-job.org** (local timezone, DST-aware)
- Schedule: **04:45–23:00 local, every 10 min** (~547 instance-hours/month — safe)
- Target: `https://garmincoach.onrender.com/api/v1/health`
- No app/code changes.

**Revisit Cloud Run (Option B) if:** the warmer proves flaky, Render changes free-tier
rules, you want to drop the cron entirely, or you outgrow the free tier and are paying
anyway (at which point Cloud Run's pay-as-you-go can be cheaper than Render Starter).

**Revisit Oracle (Option C) if:** you need guaranteed always-on with full control and are
willing to take on VM ops.

---

## Key facts & sources

- Render free tier: 750 instance-hours/month **per workspace**, 15-min idle spin-down,
  ~50s wake, suspension (never billing) on exhaustion —
  [render.com/docs/free](https://render.com/docs/free)
- Cloud Run: free tier 2M req/mo, scale-to-zero, Python cold start ~0.5–2s —
  [cloud.google.com/run](https://cloud.google.com/run)
- Cloud Run PR previews reference —
  [GoogleCloudPlatform/devrel-demos](https://github.com/GoogleCloudPlatform/devrel-demos/tree/main/app-dev/cloud-run-deployment-previews)
- Fly.io free tier ended 2024; Koyeb free scales to zero after 1h — 2026 platform reviews
- Neon: external managed Postgres, free tier, scales to zero (~1s wake), GCP regions
  available for co-location with Cloud Run
