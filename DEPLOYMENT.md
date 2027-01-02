# Deployment Guide

This system consists of three independent services:

1. **Research Agent** — discovery, scoring, qualification, contacts
2. **Outreach Agent** — campaigns, email drafting, sending, conversation (replies/follow-ups)
3. **Dashboard** — React/Vite UI that calls both agents' APIs

The Research API and Outreach Agent are deployed together behind the Server composition layer (`Server/app.py`); a dedicated Research worker is a separate, continuously running Cloud Run service built from the same image. The Dashboard is a separate static frontend. Each agent uses its own Supabase project.

Three deployment shapes exist in this repo:

| Shape | Files | Use |
|---|---|---|
| Single container | [Dockerfile](Dockerfile) | Railway/Render/any Docker host: one process serves `/research` and `/outreach` (+ optional background scheduler). **Recommended.** |
| Vercel multi-service | [vercel.json](vercel.json), `Research_Agent/vercel_app.py`, `Outreach_Agent/vercel_app.py` | Dashboard + both agents as three Vercel services. Serverless: no long-lived scheduler. |
| Dashboard only | [Dashboard/vercel.json](Dashboard/vercel.json) | Static SPA host pointing `VITE_API_URL` at a backend elsewhere. |

## Environment Variables

### Research Agent (`.env`)
```
RESEARCH_SUPABASE_URL=https://xxx.supabase.co
RESEARCH_SUPABASE_SERVICE_KEY=eyJ...
GEMINI_API_KEY=...
GEMINI_API_KEY_2=...  # Optional extra keys (rotated when a key's daily quota is exhausted)
ANTHROPIC_API_KEY=...  # Optional (alternative LLM for qualify)
TAVILY_API_KEY=...  # Optional fallback
GROQ_API_KEY=...  # Optional fallback
HUNTER_API_KEY=...  # For contact discovery
OUTREACH_API_BASE=http://localhost:8000/outreach  # Optional: enables automatic hand-off
```

### Outreach Agent (`.env`)
```
OUTREACH_SUPABASE_URL=https://yyy.supabase.co
OUTREACH_SUPABASE_SERVICE_KEY=eyJ...
RESEARCH_API_BASE=http://localhost:8000/research  # Where to fetch prospects
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USERNAME=your-email@gmail.com
SMTP_PASSWORD=your-app-password
OUTREACH_FROM_EMAIL=your-email@gmail.com
IMAP_HOST=imap.gmail.com  # Needed by the Conversation Agent to detect replies
IMAP_USERNAME=your-email@gmail.com
IMAP_PASSWORD=your-app-password
GEMINI_API_KEY=...  # The only LLM key Outreach reads: drafting, revisions, Conversation Agent (else a static template is used and the reason is shown)
CALENDLY_URL=...  # Optional: link offered in reply drafts
# Optional: Calendly integration
CALENDLY_API_TOKEN=...
CALENDLY_WEBHOOK_SIGNING_KEY=...
# Optional: extra sending accounts (each under sending.accounts in config/outreach.yaml)
SENDER2_SMTP_USERNAME=...
SENDER2_SMTP_PASSWORD=...
```

### Server (combine both agents)
When running both agents under one process, configure these in the hosting environment:
```
RESEARCH_SUPABASE_URL=https://xxx.supabase.co
RESEARCH_SUPABASE_SERVICE_KEY=eyJ...
OUTREACH_SUPABASE_URL=https://yyy.supabase.co
OUTREACH_SUPABASE_SERVICE_KEY=eyJ...
CSG_API_BASE=https://your-api.example.com  # Optional: advertise to itself
DASHBOARD_PASSWORD=...  # Required: Dashboard login; unset = protected routes return 503
AUTO_SYNC_ENABLED=false  # Optional: true enables background inbox/Calendly polling + follow-ups
AUTO_SYNC_INTERVAL_MINUTES=30  # Optional: only seeds the first interval (5-1440); the Dashboard setting wins afterwards
AUTOMATION_TRIGGER_TOKEN=...  # Secret Manager value for Cloud Scheduler
CORS_ALLOWED_ORIGINS=https://multi-agents-beta.vercel.app  # Comma-separated production origins
```

Any other variable from the two agents' `.env` files (LLM, SMTP/IMAP, Calendly, Hunter) must also be present in the process environment on a host with no `.env` files. When `.env` files do exist, `Server/app.py` reads them itself; real environment variables always take precedence. On Cloud Run, store these values in Secret Manager and grant the runtime service account access to the required secret versions. The container uses `CSG_RUNTIME_DIR=/tmp/csg` for its writable cache, export, and mutable-config runtime files.

**Do not** use the legacy `SUPABASE_URL` or `SUPABASE_SERVICE_KEY` names — each agent expects its own.

### Dashboard (`.env`)
```
VITE_API_URL=https://your-api.example.com
```

The Dashboard uses `VITE_API_URL` to append `/research` and `/outreach` automatically.

## Deployment options

### Option 1: Single backend service (recommended)

Deploy one service that runs both agents behind one port using the Server composition layer:

The repo's [Dockerfile](Dockerfile) (Python 3.12-slim) copies `Research_Agent`, `Outreach_Agent` and `Server`, installs all three as regular distributions including their YAML and prompt assets, and starts:

```
export CSG_API_BASE="http://127.0.0.1:${PORT:-8000}"
python -m uvicorn app:app --app-dir Server --host 0.0.0.0 --port ${PORT:-8000}
```

The platform's `PORT` (Railway injects it) is honored, and `CSG_API_BASE` is derived from it so the internal Research↔Outreach hand-off URLs target the right port. Build from the repo root.

**Environment variables** (configure in your hosting platform):
- `RESEARCH_SUPABASE_URL`, `RESEARCH_SUPABASE_SERVICE_KEY`
- `OUTREACH_SUPABASE_URL`, `OUTREACH_SUPABASE_SERVICE_KEY`
- `DASHBOARD_PASSWORD` (required — without it every protected route returns 503)
- API keys: `GEMINI_API_KEY`, `SMTP_HOST`, `SMTP_PORT`, etc.
- Set `OUTREACH_API_BASE` (any non-empty value) only if you want the automatic Research→Outreach hand-off; the Server rewrites it to its own `/outreach` prefix.

**Endpoints**:
- `/research/...` — all Research Agent routes
- `/outreach/...` — all Outreach Agent routes
- `/outreach/analytics/v2/summary` — analytics overview + timeseries (filters: sender, campaign_id, date_from, date_to)
- `/outreach/analytics/v2/prospects` — drill-down prospects list
- `/outreach/automation/status` — scheduler state (`PATCH /outreach/automation/settings`, `POST /outreach/automation/run`)
- `POST /auth/login` — exchange `DASHBOARD_PASSWORD` for a token (all other routes require `Authorization: Bearer <token>`, or `?token=` for WebSockets and download links; the Calendly webhooks are exempt)
- `/docs` — OpenAPI UI (`/research/docs` and `/outreach/docs` per agent)

**CORS**: `Server/app.py` allows the origin `https://multi-agents-beta.vercel.app` plus local `http://localhost|127.0.0.1:5xxx` dev origins. Set `CORS_ALLOWED_ORIGINS` to a comma-separated list when using another production Dashboard domain. Do not use `*` with credentials.

**Health check**: use `GET /healthz`. It is unauthenticated and reports only whether required backend environment variables are present; it never returns secret values. Configure Cloud Run startup/readiness probes against this route.

**Cloud Scheduler**: keep `AUTO_SYNC_ENABLED=false` on Cloud Run and create an authenticated `POST /outreach/automation/trigger` job at the desired interval. Send `X-Automation-Token` from Secret Manager. This wakes a scaled-to-zero API service; the database lease in `automation_state` prevents overlapping cycles. `AUTO_SYNC_ENABLED=true` remains suitable for Railway/local single-instance deployments.

### Dedicated Research worker on Cloud Run

Research job execution must use a separate worker service. The API service only creates durable `agent_jobs` rows and serves REST/WebSocket status; it does not execute or recover jobs. The worker polls pending and expired rows, atomically claims each row, and writes heartbeats/checkpoints through the same Research Supabase project. Its WebSocket clients remain compatible because the API streams the authoritative database snapshots.

The worker image is the same root `Dockerfile`; override its command to `python -m csg.worker`. Before deployment, verify migrations 010, 011, 012, and 013 are applied to the Research project. Migration 010 creates the durable job/checkpoint ledger, 011 creates the shared Gemini scheduler, and 012 adds provider details and persistent diagnostic events. Review each migration and target schema before applying; none is run automatically by deployment.

Build and push one immutable image, then deploy the API and worker independently. Use separate runtime service accounts and grant each only Secret Manager access to the secrets its process needs. The deployment identity needs `roles/run.admin`, `roles/iam.serviceAccountUser` on the runtime accounts, and Artifact Registry write access to publish the image; the Cloud Run service agent needs image read access.

```powershell
gcloud builds submit --tag asia-northeast1-docker.pkg.dev/PROJECT/cloud-run-source-deploy/multi_agents/multi-agents:COMMIT_SHA .

gcloud run deploy multi-agents `
   --image asia-northeast1-docker.pkg.dev/PROJECT/cloud-run-source-deploy/multi_agents/multi-agents:COMMIT_SHA `
   --region asia-northeast1 `
   --service-account csg-research-api@PROJECT.iam.gserviceaccount.com `
   --port 8080 `
   --cpu 2 `
   --memory 2Gi `
   --concurrency 10 `
   --min 0 `
   --max 5 `
   --timeout 300 `
   --cpu-throttling `
   --allow-unauthenticated `
   --startup-probe=httpGet.path=/healthz,httpGet.port=8080,periodSeconds=10,timeoutSeconds=2,failureThreshold=6 `
   --liveness-probe=httpGet.path=/healthz,httpGet.port=8080,periodSeconds=30,timeoutSeconds=2,failureThreshold=3 `
   --update-env-vars CSG_API_BASE=http://127.0.0.1:8080,RESEARCH_WORKER_VERSION=TAG,OUTREACH_API_BASE=enabled,AUTO_SYNC_ENABLED=false,CORS_ALLOWED_ORIGINS=https://multi-agents-beta.vercel.app,SMTP_HOST=smtp.example.com,SMTP_PORT=587,SMTP_USERNAME=sender@example.com,OUTREACH_FROM_EMAIL=sender@example.com,OUTREACH_FROM_NAME="CSG Outreach",IMAP_HOST=imap.example.com,IMAP_PORT=993,IMAP_USERNAME=sender@example.com,IMAP_FOLDER=INBOX `
   --update-secrets RESEARCH_SUPABASE_URL=research-supabase-url:latest,RESEARCH_SUPABASE_SERVICE_KEY=research-supabase-service-key:latest,OUTREACH_SUPABASE_URL=outreach-supabase-url:latest,OUTREACH_SUPABASE_SERVICE_KEY=outreach-supabase-service-key:latest,DASHBOARD_PASSWORD=dashboard-password:latest,RESEARCH_OUTREACH_SERVICE_TOKEN=research-outreach-service-token:latest,GEMINI_API_KEY=gemini-api-key:latest,SMTP_PASSWORD=outreach-smtp-password:latest,IMAP_PASSWORD=outreach-imap-password:latest

gcloud run deploy multi-agents-research-worker `
   --image asia-northeast1-docker.pkg.dev/PROJECT/cloud-run-source-deploy/multi_agents/multi-agents:COMMIT_SHA `
   --region asia-northeast1 `
   --service-account csg-research-worker@PROJECT.iam.gserviceaccount.com `
   --command python `
   --args=-m,csg.worker `
   --port 8080 `
   --cpu 2 `
   --memory 2Gi `
   --concurrency 1 `
   --min 1 `
   --max 1 `
   --no-cpu-throttling `
   --no-allow-unauthenticated `
   --startup-probe=httpGet.path=/healthz,httpGet.port=8080,periodSeconds=10,timeoutSeconds=2,failureThreshold=6 `
   --liveness-probe=httpGet.path=/healthz,httpGet.port=8080,periodSeconds=30,timeoutSeconds=2,failureThreshold=3 `
   --readiness-probe=httpGet.path=/readyz,httpGet.port=8080,periodSeconds=10,timeoutSeconds=2,failureThreshold=3 `
   --update-env-vars RESEARCH_SUPABASE_URL=https://PROJECT.supabase.co,OUTREACH_API_BASE=https://API_SERVICE.run.app/outreach,RESEARCH_WORKER_ENABLED=true,RESEARCH_WORKER_VERSION=TAG `
   --update-secrets RESEARCH_SUPABASE_SERVICE_KEY=research-supabase-service-key:latest,RESEARCH_OUTREACH_SERVICE_TOKEN=research-outreach-service-token:latest,GEMINI_API_KEY=gemini-api-key:latest,TAVILY_API_KEY=tavily-api-key:latest,GROQ_API_KEY=groq-api-key:latest,HUNTER_API_KEY=hunter-api-key:latest
```

Also attach any configured `GEMINI_API_KEY_2`/additional Gemini keys and optional qualification credentials such as `ANTHROPIC_API_KEY`. The worker needs Research provider variables and `OUTREACH_API_BASE` if automatic Outreach handoff is enabled; it does not need Outreach's Supabase credentials. `RESEARCH_OUTREACH_SERVICE_TOKEN` must be the same high-entropy Secret Manager value on API and worker. It authorizes only `POST /outreach/import`, `GET /outreach/jobs/{id}`, `POST /outreach/campaigns`, `GET /outreach/runs/{id}/campaign`, `POST /outreach/campaigns/{id}/prospects`, and `DELETE /outreach/research/runs/{id}`. Other endpoints still require Dashboard authentication. Do not reuse the Dashboard password or a Supabase key. Grant each runtime service account `roles/secretmanager.secretAccessor` on only its required secrets. The worker does not need `roles/run.invoker`; it calls the API using the scoped application token. Allow outbound HTTPS to Supabase, providers, and the API URL.

The API requires both Supabase URL/key pairs, `DASHBOARD_PASSWORD`, and `RESEARCH_OUTREACH_SERVICE_TOKEN`. Configure the mail host/port/user/from-address and IMAP host/port/user as plain service environment variables; store SMTP and IMAP passwords in Secret Manager. The API also needs the Research/Outreach provider keys that its enabled routes use. Add optional secrets only when configured: `TAVILY_API_KEY`, `GROQ_API_KEY`, `HUNTER_API_KEY`, `ANTHROPIC_API_KEY`, numbered Gemini keys, sender-account credentials (`SENDER2_*`, etc.), `CALENDLY_API_TOKEN`, `CALENDLY_WEBHOOK_SIGNING_KEY`, and `AUTOMATION_TRIGGER_TOKEN` if Cloud Scheduler invokes the automation trigger. `CALENDLY_URL` is a non-secret environment variable. Remove absent optional secret bindings from the example command rather than creating empty or fake secrets. Keep `AUTO_SYNC_ENABLED=false` for the Cloud Run composition service.

The worker requires only the Research Supabase URL/key, `GEMINI_API_KEY`, and `RESEARCH_WORKER_ENABLED=true`. Set `RESEARCH_WORKER_VERSION` to the immutable image tag deployed to both API and worker. Verify worker `/healthz` reports that version and `gemini_queue_backend: "shared_supabase"`, and verify `/readyz` is `ready` before routing jobs. Add `HUNTER_API_KEY` if discovery jobs perform contact search, `TAVILY_API_KEY` and `GROQ_API_KEY` only for separately enabled legacy fallback discovery, `ANTHROPIC_API_KEY` if qualification fallback is enabled, additional Gemini keys as configured, and the shared handoff token plus `OUTREACH_API_BASE` if automatic handoff is enabled. No Outreach database credentials or mail-sending credentials belong on the worker.

The API settings above are request-based CPU, minimum 0 / maximum 5 instances, concurrency 10, and a 300-second timeout. CPU 2 and memory 2Gi are example sizing values and must be adjusted to the verified current service or load test; the production configuration should not be assumed from this example. The worker uses instance-based billing / always-allocated CPU, exactly one instance (minimum 1 / maximum 1), and HTTP concurrency 1. **Keep the service-level maximum at 1** (`--min`/`--max`; `--min-instances`/`--max-instances` are each revision's own limits, and the lower maximum wins): the worker serves no requests, so a second instance only waits beside the first. On 2027-01-02 a run stopped every two to three minutes, and for up to 15 minutes each time. Cloud Run was not the cause: a careers page drawn by the browser held one very long unbroken run of text, a job-board link pattern tried every position of it, and a pattern that runs holds every thread of the process, the heartbeat too. The pattern is fixed (`ats._TENANT`, `tests/test_worker_freeze.py`). Should anything freeze the worker again, the process ends itself after three minutes (`RESEARCH_WORKER_FREEZE_SECONDS`, 0 = off) and prints `Timeout (0:03:00)!` with the exact line it stood on in the service's log; the next worker then leaves the company it was stuck on for last, and gives it up after four tries. The deployment orchestrator sets `--min=1 --max=1` on every worker deploy and leaves billing as the service has it. To set it by hand: `gcloud run services update multi-agents-research-worker --region asia-northeast1 --min 1 --max 1`. Runs started together are worked on one after the other. The deploy commands configure startup/liveness probes on `GET /healthz` and worker readiness on `GET /readyz`, port 8080. While enabled, `/readyz` reports `ready`; while intentionally disabled, it remains HTTP 200 with `paused` so Cloud Run can route to the idle revision; it returns 503 only if the lifespan is not active or is stopping. `/healthz` includes the enabled flag, worker identity, active job ID, and last scan timestamp. The maximum is not a guarantee: Cloud Run may run two instances for a while (a deploy, a replacement) and may stop any instance at any time. What keeps a run safe then is the job's lease in the database: a claim is one conditional update, so of any number of workers exactly one gets the job; a worker whose lease is over can renew, finish or checkpoint nothing, and buys nothing more (`csg/job_lease.py`); the next worker goes on from the checkpoints. This is tested against a real PostgreSQL (`Research_Agent/tests/test_worker_leases_postgres.py`).

Deploy in this order: apply any migration the release adds (the worker needs Research 010-013; current code expects Research 001-020 and Outreach 001-010 and 014-019 — 018 is documentation-only, no DDL to run; see Database setup), deploy the API revision, then deploy the worker from the same immutable image tag. The "Release checklist" below is the full sequence. Verify API `/healthz`, worker `/healthz` and `/readyz`, `worker_started` diagnostic events, and a test job's `worker_id`, `lease_until`, checkpoint rows, and terminal status. An enabled worker without the shared Supabase scheduler configuration remains unready. On SIGTERM the worker stops scanning for additional jobs. A synchronous provider call cannot be safely interrupted; Cloud Run's shutdown grace period is finite, so an active call may be terminated, leaving the job running until its lease expires (5 minutes; a job that does not end within 4 seconds of the SIGTERM is handed back first, and is then taken over at once) and a replacement worker reclaims it. Completed checkpointed work is reused; a provider call interrupted before its result is checkpointed can repeat (one request; a finished reading for leaders is kept at once). Do not delete old `agent_jobs` rows as part of deployment.

**Independent rollback**: keep migration 010 applied; it is additive and the previous API does not depend on it. Roll the API back without changing the worker using `gcloud run services update-traffic multi-agents --region asia-northeast1 --to-revisions=KNOWN_GOOD_API_REVISION=100`. Roll the worker back independently with `gcloud run services update-traffic multi-agents-research-worker --region asia-northeast1 --to-revisions=KNOWN_GOOD_WORKER_REVISION=100`. If rolling the API back to a revision that executes jobs in-process, first deploy a worker revision with `RESEARCH_WORKER_ENABLED=false`, route 100% worker traffic to that paused revision (`gcloud run services update-traffic multi-agents-research-worker --region asia-northeast1 --to-latest`), and verify the active revision reports `/readyz` `{"status":"paused"}`, `/healthz` reports `worker_enabled:false`, and `worker_disabled` is logged. Confirm prior worker revisions have 0% traffic and inspect active `agent_jobs` leases before shifting API traffic. To resume worker processing, deploy/update with `RESEARCH_WORKER_ENABLED=true` and verify the enabled revision is receiving traffic. If migration rollback is later required, first roll both services to versions that do not call the RPC and verify no checkpoint reads are in flight; only then should a database owner remove the function/table. Do not drop the migration as part of routine application rollback.

#### Automated deployment from `main`

The root [cloudbuild.yaml](cloudbuild.yaml) builds, verifies and deploys both Cloud Run services. Create a Cloud Build trigger in `csgroup-514114` with:

- Event: **Push to a branch**, branch regex `^main$`.
- Configuration: **Cloud Build configuration file**, location `cloudbuild.yaml` (repository root).
- Service account: the Cloud Build service account (or a dedicated deployer) with the permissions listed in [Deployment permissions](#deployment-permissions-and-health-check-authentication).

One build runs these steps in order: build the shared image tagged with `$COMMIT_SHA`, push it, validate the tag → digest record in Artifact Registry, verify the OCI revision/build-id labels in the image, resolve the pushed tag to its immutable `sha256:` digest, then run `scripts/deployment_orchestrator.py` with the digest-pinned reference.

The orchestrator deploys the API revision with `--no-traffic` and verifies that it runs the exact digest and that its service account, port, environment-variable names and command/args match the previous revision. It then deploys the Research Worker the same way (private, `--no-allow-unauthenticated`, `python -m csg.worker`), and only afterwards switches API and then Worker traffic to 100% on the new revisions. If any step fails it exits non-zero and the build fails; if a traffic switch had already started, it moves traffic back to the previous revisions. It does **not** probe `/livez` or `/readyz` and does not read the traffic split back after switching, so do that by hand (Release checklist, step 6). `gcloud run deploy` is a partial update, so scaling, CPU, memory, concurrency, timeout, probes, ingress, secrets and other environment variables are inherited from the live service.

Concurrent pushes are built independently. Each build deploys only its own digest-pinned image, but if two builds overlap the one that finishes last moves traffic last. Set the project's **Cloud Build → Build** concurrency quota to `1` (IAM & Admin → Quotas) to guarantee strict push order; otherwise avoid pushing twice within one build's runtime. Do not cancel a build mid-deploy — if a build is interrupted after a traffic switch, use the revision rollback commands above.

**Calendly webhook**: register `https://<backend>/outreach/calendly/webhook` (or the root alias `/calendly/webhook`) and set `CALENDLY_WEBHOOK_SIGNING_KEY`; the signature is verified and unsigned calls are rejected. See [Outreach_Agent/README.md](Outreach_Agent/README.md#calendly-integration).

### Option 2: Separate backend services

Deploy Research and Outreach on different services/ports (not recommended for simplicity, but possible):

**Research service** (from `Research_Agent/`, after `pip install -e .`):
```bash
python -m uvicorn csg.api:app --app-dir src --host 0.0.0.0 --port 8000
```

**Outreach service** (from `Outreach_Agent/`, after `pip install -e .`):
Set `RESEARCH_API_BASE=<research-service-url>` (no `/research` suffix when running standalone), then:
```bash
python -m uvicorn outreach.api:app --app-dir src --host 0.0.0.0 --port 8001
```

Caveats of this mode: there is **no dashboard auth** (the password middleware lives in `Server/app.py`) and **no background scheduler** (automatic polling only runs under the Server). The Dashboard supports a single backend origin with `/research` and `/outreach` appended (`VITE_API_URL`), so put a reverse proxy in front that maps those two prefixes to the two services.

### Option 2b: Vercel multi-service

[vercel.json](vercel.json) declares three services — `dashboard` (Vite), `research_agent` and `outreach_agent` (FastAPI via each agent's `vercel_app.py`, which mounts the app at `/research` / `/outreach`) — with rewrites routing `/research/*` and `/outreach/*` to the right service and everything else to the Dashboard. Service bindings inject `RESEARCH_SERVICE_URL` / `OUTREACH_SERVICE_URL`, which the agents prefer over `RESEARCH_API_BASE` / `OUTREACH_API_BASE`. Each agent service needs its own `*_SUPABASE_*` pair and provider keys. This path bypasses `Server/app.py`, so it has no dashboard password middleware and no background scheduler — use Option 1 if you need either.

### Option 3: Dashboard deployment

The Dashboard is a static-friendly SPA. Deploy it to any static host (Vercel, Netlify, AWS S3, etc.):

```bash
cd Dashboard
npm run build
# Output is in dist/ — deploy this folder (a production bundle built without `VITE_API_URL` throws on load)
```

[Dashboard/vercel.json](Dashboard/vercel.json) rewrites every path to `index.html` for SPA routing. The login token is kept in `sessionStorage`.

Set `VITE_API_URL` in your hosting environment to point to your backend:
```
VITE_API_URL=https://your-api.example.com
```

## Release checklist (every push to `main` deploys)

Pushing to `main` starts three things at once, and none of them waits for another: GitHub CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)), the Cloud Build trigger (builds one image, verifies it and deploys the API and the Research worker through the orchestrator), and the Dashboard build on Vercel (the repository is linked to a Vercel project). [cloudbuild.yaml](cloudbuild.yaml) has no test step and CI does not gate it, so **a red check does not stop a deploy**. Every step below is therefore done by a person, in order.

### 1. Before committing
- [ ] `git status` and `git diff`: the commit holds only what this release is meant to ship. Unrelated or unfinished work stays out of it.
- [ ] No secrets, `.env` files, exports or local artifacts in the diff (`.env` is git-ignored in each project).
- [ ] Docs updated for anything user-facing: the agent's README, `CLAUDE.md` when structure or a behaviour rule changed, and this file when deployment changed.

### 2. Test locally (all must pass)
```bash
cd Research_Agent && python -m pytest
cd Outreach_Agent && python -m pytest
cd Server && python -m pytest          # needs all three packages installed: pip install -e Research_Agent -e Outreach_Agent -e Server
cd Dashboard && npx tsc -b --noEmit
cd Dashboard && npm test               # Windows: start from an upper-case drive path (C:\dev\...), see CLAUDE.md "Common issues"
```
CI's Dashboard typecheck step is `continue-on-error` and CI does not run Vitest, so these two Dashboard commands are the only guard. Tests that need a real Postgres are skipped locally; a change to a database function or trigger needs its migration reviewed by hand (step 3).

### 3. Database and configuration
- [ ] **Migrations.** A release that adds one ships a new `migrations/NNN_*.sql` and the same change in `schema.sql`. Deployment never runs migrations: a database owner reviews the SQL and applies it in the Supabase SQL editor **before** the push, unless the release notes say the code works in either order (Research migration 015 does). Research is at 020 (`Research_Agent/docs/advancement/verify_019_readonly.sql` is a read-only check that 019 and its guard are in place); Outreach is at 019 (`014b` only after confirming every past send used the default account). **Outreach 018 (`bounced` stage) is documentation-only — there is no DDL to run**, because `outreach_items.stage` is plain TEXT with no CHECK/ENUM and validity lives in the Python layer (same as 007); the code works against the existing schema with nothing applied.
- [ ] **Variables and secrets.** A new one is created in Secret Manager, granted to the runtime service account (`roles/secretmanager.secretAccessor`) and attached to the service that reads it (the worker never gets Outreach or mail credentials). The orchestrator compares the new revision's service account, port, environment-variable names and command/args with the previous revision, so read `scripts/deployment_orchestrator.py` before relying on a push to introduce a new name. Never put a secret in the repository, the Dashboard bundle or a commit message.
- [ ] `VITE_API_URL` is baked into the Dashboard at build time; changing it needs a new Dashboard build.

### 4. Commit and push
- [ ] One logical change per commit, with a message that says what changed and why. Push to `main` only once steps 1-3 are done. Never force-push `main`, and do not push twice within one build's runtime (see the concurrency note under "Automated deployment from `main`").

### 5. Watch the deploy
- [ ] CI: Research, Outreach and Server tests, the Dashboard typecheck and the worker-image Chromium check.
- [ ] Cloud Build: the build for the commit finishes successfully. Do not cancel it mid-deploy. A failure before the traffic switch leaves the previous revisions serving; a failed switch restores them.
- [ ] Vercel: the Dashboard deployment for the commit is Ready.

### 6. Verify the release
- [ ] The API answers `GET /livez` (Cloud Run intercepts `/healthz`). The revision serving 100% of traffic carries the commit's image, on both `multi-agents` and `multi-agents-research-worker` (worker `/livez` and `/readyz` are private and need an ID token; its `/healthz` reports `RESEARCH_WORKER_VERSION`).
- [ ] Log in to the Dashboard with a hard refresh (so the new bundle loads) and open the pages the release touched.
- [ ] Exercise the changed behaviour on test data (for Outreach, the synthetic Test Campaign) or read-only. Never verify by sending real mail.

### 7. Data steps are separate and need their own approval
Nothing in a deploy writes production data. These each need an explicit go-ahead, a dry run first (where the command has one) and a record of what was run: `csg ... --apply` commands (`extend-tier-c`, `exclude-tier-c`, `process-tier-c`, `select-top`, `redetect-ats`, ...), Outreach imports and "Add prospects", anything that calls Gemini or Hunter (it spends quota or credits), and anything that sends mail. Run them only after the deployed code includes the behaviour they rely on (for example a Research API that serves the new record, and an Outreach build that accepts the tiers and the minimum score).

### 8. Roll back
- API and worker: shift traffic to the previous revision with the commands under "Independent rollback", each service on its own.
- Dashboard: promote the previous Vercel deployment, or revert and push.
- Code: `git revert` and push (a new commit, so it deploys again). Do not rewrite `main`.
- A rollback does not undo data written by an `--apply` command, an import or a sent email, and migrations are additive and are not rolled back with the application.

## Database setup

Each agent uses its own Supabase project. For each project:

1. Create a new Supabase project.
2. In the SQL editor, paste the schema:
   - Research Agent: [Research_Agent/schema.sql](Research_Agent/schema.sql)
   - Outreach Agent: [Outreach_Agent/schema.sql](Outreach_Agent/schema.sql)
3. Copy the project's URL and service-role key (Settings → API) to your `.env`.
4. Apply every migration newer than the existing project's recorded state. Research currently has migrations `001` through `020` (including both `006` files; `019` makes a run's recorded Top-N selection write-once, and `Research_Agent/docs/advancement/verify_019_readonly.sql` checks it read-only); Outreach has `001` through `010`, `014`, `015`, `016` (durable `agent_jobs`), `017` (learning snapshots), `018` (the `bounced` stage — documentation-only, no DDL to run, same as `007`) and `019` (`api_usage`). Apply `014b_backfill_sender_email.sql` only after confirming every past send used the default `OUTREACH_FROM_EMAIL` account. Do not run migrations blindly against production; review them in the Supabase SQL editor first. The complete `schema.sql` files are idempotent and include the current assessment, evidence, durable jobs/checkpoints, Calendly, follow-up, learning, optimization, and automation tables.

## Monitoring & logs

- **Backend**: Both agents log to stdout (default for FastAPI/Uvicorn). Capture these in your logging platform.
- **Dashboard**: Client-side errors are typically logged to browser console; use a frontend monitoring service for production.

### Key endpoints for health checks

- `GET /healthz` — unauthenticated Cloud Run process/configuration probe
- `GET /research/docs` — Research Agent OpenAPI (if reachable, agent is up)
- `GET /outreach/docs` — Outreach Agent OpenAPI (if reachable, agent is up)
- `GET /outreach/automation/status` — scheduler state and last cycle result (requires auth)

Every route except `/auth/login`, `/healthz`, the Cloud Scheduler trigger, and the Calendly webhooks needs the dashboard token.

## Supabase usage

The Free Plan allows, per organisation and month, 5 GB of egress (what the databases answer), 1 GB of log ingestion (roughly one line per request) and 0.5 GB per database. Work costs little of it; repeated reads do. What keeps usage low, and what may be tuned:

| What repeats | Cost when idle | Setting |
|---|---|---|
| Research worker looking for jobs | 1 request every 30 s; every 5 s for 2 minutes after any work | `RESEARCH_WORKER_POLL_SECONDS` (5), `RESEARCH_WORKER_IDLE_POLL_SECONDS` (30), `RESEARCH_WORKER_IDLE_AFTER_SECONDS` (120) |
| Worker `/readyz` probe | None while the scan succeeds, plus one scheduler check every 15 minutes | none; a database that stops answering is reported within 90 s |
| API looking for Outreach jobs to recover | 1 request a minute while an instance is up | none; a new job starts at once and does not wait for it |
| Automation cycle | About 16 requests, no company record when nothing is unsent | the sync interval on the Campaigns page |
| An open page watching a run | 1 small request every 3 s, shared by all viewers of one server, and a status read every 15 s | none |

A run started while the worker is idle begins up to 30 seconds later than before.

**Watching it.** Each process prints one JSON line an hour (`message: "supabase_usage"`) with its requests, bytes, costliest tables and, after an hour, a projected month; the severity is `WARNING` from 60% of a limit. In Cloud Logging: `jsonPayload.message="supabase_usage"`. The Research Usage page shows the API server's own numbers, and the worker's `/healthz` carries its totals. These are counts of one process since it started, not the bill: the authority is Supabase → Organization → Usage. No warning ever pauses research, sending or replies.

**After a deploy that touches database code**, compare one full day in Supabase's usage charts with the day before. An idle day should stay under about 50 MB of egress and 10,000 requests.

`research_diagnostic_events` holds old `job_status_read` rows written by earlier versions. Nothing writes them any more and nothing reads them; they are kept until a person decides otherwise.

## Gemini cost controls (optional, off by default)

Research worker variables `RESEARCH_OPT_SKIP_REASK`, `_LOW_THINKING`, `_SEARCH_BUDGET`, `_DISCOVERY_ON_DEMAND`, `_OUTPUT_LIMIT`, `_REASK_STAGES` (they aim at Gemini spend) and `_PAGE_FIRST` (stronger evidence, no saving). None is set by a deploy. The one live test of the first five together lost evidence; leave `_LOW_THINKING` off. See `Research_Agent/docs/cost_controls.md` for what each does, its quality risk and the A/B check to run first.

**Verified-facts rule (Outreach).** Research's company record carries `field_support`, and Outreach uses only
claims flagged there. Deploy Research and Outreach together, then import each active run again
(`POST /outreach/import`); until then those companies' claims are left out of new wording, and approved unsent
emails return to review once. See the Outreach README, "Verified facts only".

## Research pipeline V2 (off by default)

`RESEARCH_PIPELINE=v2` replaces the searching stages with one request that reads the company's own pages without search, then searches only for what is still open. Unset, the original pipeline runs. A deploy never sets it, and neither direction needs a migration.

### What the release changes even with V2 off

Turning V2 off does not undo these. The only way back is to roll the revision back.

- **Outreach verified facts.** Drafts, replies and follow-ups use only company claims Research marks as supported (`field_support`). Prospects cached earlier have no marks, so those claims are left out until the run is imported again (`POST /outreach/import`). An approved, unsent, model-written email that may rest on an omitted claim returns to review once.
- **Outreach role selection and draft checks.** Hybrid titles are judged by the job description. Stored quality results show as stale until refreshed.
- **Research labels.** A value reads Verified only when its evidence supports it; qualification notes use only such values.
- **Research eligibility.** A company that research or discovery places outside the run's states (by its accepted headquarters; an office there does not count) is not selected, qualified, searched for contacts or handed over, so a run can score more Tier A/B/C companies than its campaign holds. The run summary and the Companies page name each one with the reason. A company's own page that states its headquarters counts as evidence, and renamed companies are recognised.

### Settings

| Variable | Service | Default | Meaning |
|---|---|---|---|
| `RESEARCH_PIPELINE` | worker and API | unset | `v2` enables the pipeline |
| `RESEARCH_JOBS_FIRST` | worker and API | unset (off) | V2 only: skip the searches for a company that cannot reach Tier C (`Research_Agent/docs/jobs_first_plan.md`); the company page then offers "Research fully" |
| `RESEARCH_JOBS_FIRST_NO_SOURCE` | worker and API | unset | `limit` also skips a company for which no job source was found; openings are not ruled out |
| `RESEARCH_JOBS_FIRST_MONITOR` | worker and API | unset (off) | V2 only, monitoring: openings are checked before the searches and the possible saving and missed prospects are reported; every company is still researched in full, even with `RESEARCH_JOBS_FIRST` on. No model calls; runs take longer (`Research_Agent/docs/jobs_first_monitoring.md`) |
| `RESEARCH_SEARCH_PROVIDER` | worker | unset (Google) | V2 only: `exa`, `serper` or `hybrid` (both) answers research's searches and Gemini reads the results without its search tool. Needs `EXA_API_KEY` / `SERPER_API_KEY` and the provider named in `RESEARCH_SEARCH_PERMISSION_CONFIRMED` (its terms allow storing results), otherwise Google is used (steps below; `Research_Agent/docs/search_providers.md`) |
| `RESEARCH_LEADERSHIP_AFTER_TIER` | worker | unset (off) | hybrid only: the second reading for leaders waits for the score and is skipped for a company that scored Tier D (`Research_Agent/docs/cost_steps_1_3.md`) |
| `RESEARCH_SECOND_LEADER_SEARCH_AFTER_TIER` | worker | unset (off) | with the switch above: Exa's second search for leaders waits too, and is not made for a company that scored Tier D (`Research_Agent/docs/serper_discovery.md`) |
| `RESEARCH_DISCOVERY_PROVIDER` | worker | unset (Google) | `serper` finds a run's companies with plain Serper searches that Gemini reads without its search tool. Needs `SERPER_API_KEY` and `serper` in `RESEARCH_SEARCH_PERMISSION_CONFIRMED`, otherwise Google is used; Google also fills in when companies are missing. Saves money only once Google's free 5,000 searches a month are used up (`Research_Agent/docs/serper_discovery.md`) |
| `RESEARCH_V2_LEGAL_PAGE_CHARS` | worker | unset (off) | V2 only: privacy, terms and cookie pages are cut to their opening (this many characters) and the sentences about the company; suggested value `2000` |
| `RESEARCH_V2_CITE_BY_NUMBER` | worker | unset (off) | V2 only: Gemini cites pages and results by number and answers on one line; the exact address is put back when the reply is read (`Research_Agent/docs/cost_steps_4_5.md`) |
| `RESEARCH_V2_KEEP_SITE_ANSWERS` | worker | unset (off) | V2 only: products and customers proved by the company's own pages, and partners those pages state, are not searched for again (`Research_Agent/docs/cost_steps_4_5.md`) |
| `RESEARCH_DISCOVERY_CHECK_HQ` | worker and API | on | settles where a discovered company is headquartered before research and leaves out one outside the run's region, or that nothing places in it; `false` turns it off. Its own site is read first (free, up to 4 minutes per search round), then a look-up at $0.001 to $0.008 a company with Serper/Exa, or Google for ten at a time when neither can be used (up to 3 minutes; usage stage `hq_check`) |
| `RESEARCH_DISCOVERY_CHECK_FIT` | worker and API | unset (on only when Serper finds the companies) | free check before research: leaves out a company that is not in technology and has no opening that could bring it to Tier C, and an IT services firm plain searches found; named in the run with the reason; `true`/`false` decides either way (`Research_Agent/docs/serper_discovery.md`) |
| `RESEARCH_REFRESH_OUTDATED` | worker and API | on | a reused company's out-of-date values, and the required values an out-of-region run left unfinished, are asked for (paid, only those values); `false` reuses stored research as it is |
| `RESEARCH_MAX_USD_PER_COMPANY` | worker and API | unset (no limit) | optional: estimated research spend allowed per company (V2) |
| `RESEARCH_RUN_MAX_USD` | worker and API | unset (no limit) | optional: estimated spend limit for one run, both pipelines |
| `RESEARCH_V2_MAX_REQUESTS` | worker and API | 6 | research requests per company (V2); a count, not a spending limit |
| `RESEARCH_V2_DISCOVERY_QUERIES` | worker and API | 12 | search queries asked of discovery |
| `OUTREACH_GEMINI_DAILY_MAX_USD` | API | unset | daily limit for drafting and replies; independent of V2 |
| `OUTREACH_GEMINI_FLEX` | API | unset (off) | half-price Flex for the drafts a background import writes; replies and drafts a person asks for stay standard |
| `OUTREACH_GEMINI_FLEX_TIMEOUT_SECONDS` | API | 90 | how long one Flex draft is waited for, at most 90 |

By default spending never stops research, so watch the AI Usage tab and keep a budget alert on the Google Cloud billing account. If a limit is set, its amounts are estimates at list price, not the bill, and a reply larger than expected can pass it by the difference. A service that was given `RESEARCH_RUN_MAX_USD` or `RESEARCH_MAX_USD_PER_COMPANY` keeps it until it is removed (`--remove-env-vars`). Other tuning variables are listed in `Research_Agent/.env.example`.

### Flex processing (off by default)

`RESEARCH_GEMINI_FLEX=true` on the research worker (and `multi-agents`) sends research calls as Flex PayGo: token prices are halved, search queries are not, and no request, prompt or acceptance rule changes. It covers research calls only. `RESEARCH_GEMINI_FLEX_STAGES=discovery,qualify` adds discovery and qualification, and `OUTREACH_GEMINI_FLEX=true` on `multi-agents` adds the drafts an import writes; in all three a request Flex does not answer goes to the standard service (`Research_Agent/docs/cost_steps_1_3.md`). Job search and replies are never Flex.

- Check the key first: `python scripts/probe_flex.py` (one paid request) must print `ON_DEMAND_FLEX`.
- A request is waited for `RESEARCH_GEMINI_FLEX_TIMEOUT_SECONDS` (default 900, at most 1800), so a run can take much longer. Giving up early would pay twice.
- Google can end a request itself after about 10 minutes (504 `DEADLINE_EXCEEDED`). It is asked once more, never twice (`RESEARCH_STAGE_RETRIES=0` switches this off for research stages). In `api_usage` the ended attempt has no cost and `error_details.cost_unknown`; compare such rows with the Google bill, because Google does not say whether it charges for them.
- Flex is throttled more than standard. A refused request follows the existing retry, then the company is queued and resumed like any rate limit; it is not moved to the standard rate.
- The AI Usage tab prices a row at the Flex rate only when the reply says Flex served it (`pricing_version` ends in `+flex`). No migration.

`RESEARCH_OPT_RETRY_KEY_FIELDS=true` narrows the prompt's "search again" instruction to scoring and hiring inputs. It was tested on five companies and saved no search queries: leave it unset.

### Exa-Serper hybrid search (off by default)

`RESEARCH_SEARCH_PROVIDER=hybrid` sends research's own searches to Exa (3 per company) and Serper (about 15) instead of Google Search; discovery keeps Google unless `RESEARCH_DISCOVERY_PROVIDER=serper`. It needs `RESEARCH_PIPELINE=v2`, both keys and the recorded permission; with any of them missing, research uses Google and the company's record says why (`_v2.search_provider_not_used`). Rules and measurements: `Research_Agent/docs/search_providers.md`.

Research runs only in the worker, so only `multi-agents-research-worker` needs these settings. Run the commands in Cloud Shell (bash) with no research job running.

```bash
gcloud config set project YOUR_PROJECT_ID
REGION=asia-northeast1; SERVICE=multi-agents-research-worker

# 1. Which revision serves now (for going back), and whether V2 and Flex are set. Prints no secret.
REV=$(gcloud run services describe $SERVICE --region $REGION --format=json \
  | jq -r '.status.traffic[] | select(.percent==100) | .revisionName'); echo "$REV"
gcloud run revisions describe $REV --region $REGION --format=json \
  | jq -r '.spec.containers[0].env[] | select(.name=="RESEARCH_PIPELINE" or .name=="RESEARCH_GEMINI_FLEX") | "\(.name)=\(.value)"'

# 2. Store the keys. Run these two lines ONE AT A TIME: each waits for the key to be pasted, then Enter. It is not shown or kept.
read -rs KEY && printf %s "$KEY" | gcloud secrets create exa-api-key --data-file=-; unset KEY
read -rs KEY && printf %s "$KEY" | gcloud secrets create serper-api-key --data-file=-; unset KEY

# 3. Let the worker's service account read them.
SA=$(gcloud run services describe $SERVICE --region $REGION --format='value(spec.template.spec.serviceAccountName)')
for S in exa-api-key serper-api-key; do
  gcloud secrets add-iam-policy-binding $S --member="serviceAccount:$SA" --role=roles/secretmanager.secretAccessor
done

# 4. Attach the keys and switch the hybrid on. ^@^ makes @ the separator, because one value contains a comma.
gcloud run services update $SERVICE --region $REGION \
  --update-secrets EXA_API_KEY=exa-api-key:latest,SERPER_API_KEY=serper-api-key:latest \
  --update-env-vars '^@^RESEARCH_SEARCH_PROVIDER=hybrid@RESEARCH_SEARCH_PERMISSION_CONFIRMED=exa,serper'

# 5. Send traffic to the new revision: without this it serves nothing.
gcloud run services update-traffic $SERVICE --region $REGION --to-latest
```

If a secret already exists, `gcloud secrets versions add exa-api-key --data-file=-` replaces its value. Do not leave step 5 out: a later push compares variable names with the serving revision and fails if they differ.

Then run 3 to 5 companies and look at the AI Usage tab: Exa and Serper each show searches, and Google Search shows only discovery's. If they show none, open a company's record and read `_v2.search_provider_not_used` (`no_key`, `permission_not_confirmed`).

Back to Google, keys kept:

```bash
gcloud run services update $SERVICE --region $REGION --remove-env-vars RESEARCH_SEARCH_PROVIDER
gcloud run services update-traffic $SERVICE --region $REGION --to-latest
```

### Enable for a controlled rollout

Traffic is pinned to named revisions, so a changed variable creates a revision that serves nothing until traffic is moved to it. Note the revision serving now, then, with no research job running:

```bash
gcloud run services update multi-agents-research-worker --region asia-northeast1 --update-env-vars RESEARCH_PIPELINE=v2
gcloud run services update-traffic multi-agents-research-worker --region asia-northeast1 --to-latest
```

`--to-latest` leaves the service following new revisions until the next deploy pins it again. Repeat both commands for `multi-agents`. Start with one run of 3 companies and check, before a larger one: cost on the AI Usage tab, how many companies are Tier A/B, missing fields, job sources, and that every draft states only supported facts. Approve and send nothing as part of the check.

### Disable

Remove the variable; do not only move traffic back, because the next deploy inherits the service's latest variables.

```bash
gcloud run services update multi-agents-research-worker --region asia-northeast1 --remove-env-vars RESEARCH_PIPELINE
gcloud run services update-traffic multi-agents-research-worker --region asia-northeast1 --to-latest
```

Repeat for `multi-agents`. Companies already researched by V2 stay as stored.

### Evidence so far

The last end-to-end test (3 Georgia companies) cost an estimated $2.81, $0.94 per company, above the $0.80 target; discovery was $1.01 of it. One company reached Tier B with a draft and two were Tier D (one behind a 403, one since renamed). The fixes made after that test (discovery query budget, rename detection, role classification, message checks, optional run limits) are covered by offline tests only. See `Research_Agent/docs/cost_architecture_v2.md`.

## Scheduled email sending

An approved email with a scheduled time is sent automatically (`outreach/scheduled_send.py`). Only schedules set through the current schedule action count (older ones were reminders); leaving the approved stage cancels it; one more than 24 hours overdue is dropped, not sent; every ordinary send check applies; a per-campaign lease keeps a Send click and the scheduler from mailing the same campaign at once.

Cloud Run sleeps between requests, so **nothing is sent on time without a Cloud Scheduler job**. Create it once (the API service needs `AUTOMATION_TRIGGER_TOKEN`):

```bash
# Only if the secret does not exist yet:
openssl rand -hex 32 | tr -d '\n' | gcloud secrets create AUTOMATION_TRIGGER_TOKEN --data-file=-
SA=$(gcloud run services describe multi-agents --region asia-northeast1 --format='value(spec.template.spec.serviceAccountName)')
gcloud secrets add-iam-policy-binding AUTOMATION_TRIGGER_TOKEN --member="serviceAccount:$SA" --role=roles/secretmanager.secretAccessor
gcloud run services update multi-agents --region asia-northeast1 --update-secrets AUTOMATION_TRIGGER_TOKEN=AUTOMATION_TRIGGER_TOKEN:latest
gcloud run services update-traffic multi-agents --region asia-northeast1 --to-latest

gcloud services enable cloudscheduler.googleapis.com
URL=$(gcloud run services describe multi-agents --region asia-northeast1 --format='value(status.url)')
gcloud scheduler jobs create http outreach-scheduled-send --location asia-northeast1 --schedule '*/5 * * * *' \
  --uri "$URL/outreach/automation/send-scheduled" --http-method POST --attempt-deadline 600s --max-retry-attempts 0 \
  --headers "X-Automation-Token=$(gcloud secrets versions access latest --secret AUTOMATION_TRIGGER_TOKEN)"
```

Email leaves up to 5 minutes after the chosen time. The Dashboard warns when scheduling if nothing has checked for due email in 15 minutes. Where `AUTO_SYNC_ENABLED=true` (Railway, local), the in-process loop sends instead and no job is needed.

## AI usage monitoring (Gemini tokens & cost)

**Filtering by research run.** The AI Usage & Cost tab has a *Research run* list (every saved run) that works alone or with a date range and applies to the cards, charts, stage table, request log and every export. A run keeps its requests whenever they were made (later qualification and drafting included). Days, custom ranges, chart buckets and exported times are in the viewer's local time (the Dashboard sends `tz_offset`; stored rows stay UTC). In exports, `est_cost_usd` is the token cost and `total_cost_usd` adds searches at list price. No migration is needed.

**The tab also shows** daily, weekly and monthly trends; a custom date range (local days); a comparison with the period of the same length before it (read only when ticked); request log filters by agent, model, stage, company, run and status; summary and detailed CSV/Excel exports for both agents, and exports of the filtered log (at most the newest 100,000 requests per file, said in the file when reached).

**Four services, apart and together.** The tab counts Gemini (tokens), Google Search (queries made inside Gemini requests), Exa and Serper (one `api_usage` row per search attempt, `provider` `exa`/`serper`, no migration needed). `usage_insights.services` gives each one's calls, searches, tokens, failures, retries and cost, and a total that counts every request once: Google's searches have no calls of their own. For an Exa or Serper row the stored `est_cost_usd` is the search's price, so every page, breakdown and export shows it as a search cost, never as a token cost. The breakdown can be grouped by service, the request log and exports filtered by one (`provider=gemini|google_search|exa|serper`, or `all_services`, which leaves out Hunter and retired providers), and *Per research run* divides what the runs that researched companies spent by their number. A search that failed is counted at no cost. New export columns (`searches`, `exa_searches`, `exa_cost_usd`, `serper_searches`, `serper_cost_usd`) come after the older ones. The bills are in Google Cloud Billing and in the Exa and Serper accounts.

**Requests from before cost monitoring** have token totals but no price or search count. They are priced when read (prompt as input, all other tokens as output, no cache discount) and marked `cost_basis = estimated_from_totals` in exports; nothing stored changes. Their searches cannot be recovered, so a range that includes them understates search cost, and the tab says so.

**Average costs** use fully recorded requests only (a company with any older request is left out) and include every search at list price. *Per researched company* and *per qualified prospect* divide all Research spend in the range (discovery, research, job search, qualification) by the companies with a successful research or qualification request in it. *Per generated draft* divides drafting and revision spend by companies drafted, per campaign. A range that cuts a run in half skews them.

**Unusual-usage alerts** (`usage_insights.py`, identical in both agents) are worked out when the page is read and never stop or slow a request: a request over $1, 40 searches or 60,000 thinking tokens; a company over $2 in the range; more than 20% of 20 or more requests failing; a latest day over three times the usual; searches in the range beyond one free monthly allowance.

Every Gemini call in both agents records one `api_usage` row per **attempt** (first try, retry, repair, redraft), with the model, processing stage, run/company/campaign, the measured token breakdown from Gemini's `usage_metadata` (input, output, thinking, cached, tool-use), the grounding-request count, and an **estimated** cost. The Dashboard → Research → Settings → **AI Usage & Cost** tab reads both agents and shows totals, per-agent/stage/model/company/campaign breakdowns, daily cost trends, per-unit estimates, retry/failure overhead, a paginated request log and CSV/Excel export.

**What is measured vs estimated.** Token counts are measured (from `usage_metadata`); only the per-token *prices* are assumed, from `config/pricing.yaml`. Every dollar figure is labelled an estimate in the UI and in every export. Token semantics are handled without double-counting (cached ⊂ prompt; thinking separate from candidates, billed at the output rate; tool-use additive): see `cost.py` (identical in both agents, kept in step by `Server/tests/test_cost_parity.py`).

**Pricing.** `config/pricing.yaml` (one per agent, kept identical) holds per-model rates and a `pricing_version`. To apply a rate change, edit the file and bump `pricing_version`; rows keep the version that priced them. The committed values are the **confirmed** `gemini-3.8-flash` Vertex rates from the Nov–Dec 2026 bill — input $1.50/M, output $7.50/M, cached input $0.15/M — which reproduce that bill's token lines exactly; replace them only if your effective (committed-use / tier) rate differs, then reconcile the panel's monthly total against the Vertex AI line on the GCP bill.

**Grounding** (Google Search) is the **single largest Vertex line item** (≈58% of spend on that bill) and is billed per **grounding query**, with a free allowance of **5,000 queries per calendar month** shared across Gemini 3 models (Google's published rule) — for Gemini 3 each query is billed once that month's allowance is spent, *not* one charge per prompt. The per-call row records the measured `grounding_requests` (from `web_search_queries`); every dollar figure in the panel and the exports prices **every query at list price** (`grounding.est_cost_usd`), for any date range. Beside it the panel says what the same queries would cost if the whole monthly allowance were still available (`grounding.after_allowance_usd`, month by month with `cost.grounding_cost_by_month`; absent for a single run): the allowance belongs to the account, so neither figure is the bill. **Actual charges are only in Google Cloud Billing.** `grounding.by_month` in the `/settings/usage` response carries the per-month split; `grounding.free_requests_per_month` in `pricing.yaml` is the **per-month** allowance (5,000). The month-by-month rule reproduces the Nov–Dec 2026 bill: 85,880 queries − (5,000 × 2 months) = 75,880 billable × $14/1,000 = $1,062.32.

**One model, enforced.** Every Gemini call in Research, Outreach and the Conversation Agent uses `gemini-3.8-flash` and nothing else. The single source of truth is `model_guard.py` (byte-identical in both agents, kept in step by `Server/tests/test_cost_parity.py`): each agent's model constant derives from `model_guard.GEMINI_MODEL`, and every generate site calls `model_guard.enforce()` just before the API call, which raises on any other model (Pro, Flash-Lite, older Flash) or a `None`/SDK-default. A regression test in each agent (`test_model_guard.py`) also scans the source for any stray disallowed model literal, so an accidental model change fails tests rather than reaching the bill. The monitoring records both the requested model and the model Gemini returns, so a server-side substitution would also show up on the Usage tab.

**Overhead and safety.** Tracking is non-blocking: one bounded background-writer thread drains a capped queue, a full queue drops the row (counted in `dropped_records`, surfaced on the panel, never silent), and the process drains gracefully at exit. A tracking failure never interrupts research, drafting or sending. No prompt or response text is stored — counts, ids and the cost estimate only. At 300–400 emails/month this is ~4,000 small rows (~1–2 MB); the log view pages by keyset (never OFFSET) so reads stay inside the Supabase budget (`tests/test_supabase_usage.py` pins this).

**Migrations (apply by hand; never run by a deploy).** Research: `migrations/020_api_usage_cost_columns.sql` (additive columns on the existing `api_usage`). Outreach: `migrations/019_api_usage.sql` (creates `api_usage`). Both are safe to re-run (`IF NOT EXISTS`), and the application degrades to "no usage data" if they are not yet applied, so code and schema can be applied in either order.

## Scaling considerations

- **Research discovery** (`csg discover`) can be long-running and memory-intensive; consider async job processing if runs grow large.
- **Outreach personalization** is per-item and Gemini-dependent (one `GEMINI_API_KEY`, no fallback provider); plan for Gemini rate limits and the daily quota, which Outreach shares with Research when both run in one process.
- **Conversation Agent, inbox, Calendly, and follow-up polling** use the Cloud Scheduler trigger on Cloud Run because scaled-to-zero instances do not run in-process timers. The database lease in `automation_state` stops multiple replicas double-running a cycle. `AUTO_SYNC_ENABLED=true` remains for Railway/local single-instance deployments; otherwise polling is manual.
- **Learning & Optimization** recomputation is synchronous per-request; at high volumes, move to event-driven or frontend caching.
- **Analytics** uses paginated fetch to work around Supabase's 1000-row cap; high-volume instances may benefit from a dedicated aggregate store.

## Rollback & disaster recovery

- Each agent's database is separate. Deleting or redeploying one never affects the other.
- Dashboard has no persistence; a deployment/redeploy has no data loss risk.
- To rollback: shift Cloud Run traffic to the previous revision ("Independent rollback" above) or revert the commit and push; the data in both agents' Supabase databases is untouched by either. It is also **not undone**: rows written by an `--apply` command, an import or a sent email stay. See the Release checklist, step 8.

## Troubleshooting

### Backend won't start
- Check all four Supabase env vars are set (Research and Outreach URLs + service keys).
- Verify API key env vars exist (at least one LLM key for Research, SMTP for Outreach).
- Check Python version is 3.11+.

### Dashboard shows "One or more agents unreachable"
- Verify `VITE_API_URL` points to a running backend (it is baked in at build time).
- Check CORS is configured correctly — the deployed Dashboard's origin must be in `allow_origins` in [Server/app.py](Server/app.py).
- A login screen that rejects the right password, or 503s everywhere, means `DASHBOARD_PASSWORD` is unset or different on the server.
- Verify the backend port is accessible from the Dashboard's network.

### Email not sending
- Verify SMTP credentials are correct (test with `telnet` or a mail client).
- Check Gmail requires app passwords, not account password.
- Ensure the SMTP host allows connections on the given port (587 for TLS, 465 for SSL).

### Discovery quota exhausted
- If all `GEMINI_API_KEY*` are out of quota, the system falls back to Tavily + Groq. Ensure both are configured.
- Add more Gemini keys (`GEMINI_API_KEY_2`, etc.) for higher throughput.

## Reverse proxy / load balancing

If you're running behind a reverse proxy (nginx, CloudFlare, etc.):

- Ensure the proxy forwards all HTTP methods (GET, POST, PUT, PATCH, DELETE).
- Both agents stream background-job progress over WebSockets (`/research/jobs/{id}/ws`, `/outreach/jobs/{id}/ws`), so configure the proxy to upgrade the connection.
- Set `X-Forwarded-For`, `X-Forwarded-Proto` headers so the backend knows the real client IP and protocol.
- The Backend's CORS is configured in [Server/app.py](Server/app.py); adjust if needed.


## Deployment permissions and health-check authentication

The deployment orchestrator (`scripts/deployment_orchestrator.py`) keeps the
Research Worker private (`--no-allow-unauthenticated`) while still verifying
the exact new revision before switching traffic.

Prerequisites for the identity that runs the orchestrator (your gcloud user or
the CI service account):

- `roles/run.developer` (or equivalent) on both `multi-agents` and
  `multi-agents-research-worker` to create revisions and manage traffic.
- `roles/run.invoker` on `multi-agents-research-worker` so the identity can
  invoke the private Worker during health checks.
- Permission to mint ID tokens for that identity: a human user has this by
  default; a service account needs `roles/iam.serviceAccountTokenCreator`
  (or `roles/iam.serviceAccountUser`) on itself.

Health-check authentication model:

- The Worker revision URL is the **health-check target** (the exact new
  revision is probed at `<revision-url>/livez` and `/readyz`).
- The configured **service URL** (`--worker-url`) is used as the **ID-token
  audience** when available; otherwise the revision URL is used as the
  audience. Cloud Run validates the token audience against the service, so
  providing the service URL is preferred.
- The API is public and needs no token; its revision URL is probed at
  `/livez`.
- If token minting fails or the identity lacks `roles/run.invoker`, health
  checks fail closed and the deployment aborts before any traffic switch.
- User credentials cannot mint audience-scoped ID tokens. Set
  `DEPLOYMENT_INVOKER_SERVICE_ACCOUNT` to the identity that must invoke the
  private Worker (for example the API runtime account) and grant the deployer
  `roles/iam.serviceAccountOpenIdTokenCreator` on it.

### Why `/livez` instead of `/healthz`

Cloud Run's front end intercepts the exact path `/healthz` and answers `404`
before the request reaches the container (verified against both services:
`/healthz` and `/healthz?probe=1` return 404 while `/HEALTHZ` and `/livez`
reach the app). Both apps therefore also expose `/livez`, which deployment
health checks use. `/healthz` remains for local use and backwards
compatibility.
