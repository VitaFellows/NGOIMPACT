# Imparency

NGO transparency and social-impact platform. See `docs/spec/imparency-reconciled-spec-v1.md` for scope and `docs/decisions/` for recorded choices.

## Start here (developers)

1. Read `CLAUDE.md`: the non-negotiables (server-side authorization, integer money, same-transaction audit,
   Alembic-only schema changes) apply to every change.
2. Read `docs/SECURITY-STATUS.md`: what the 2026-12 security review found and how each finding was closed,
   what to configure before going live, and the known limitations. The patterns to follow when adding
   routes are at the top.
3. Read `docs/decisions/ADR-0004-security-hardening.md` for why those patterns exist.
4. Before a PR, run the backend tests, `alembic check`, and the frontend typecheck and build. CI runs the
   same checks on every push and pull request.

## What exists

- **Accounts:** register, sign in, sign out (revokes that session), session expiry. Passwords are Argon2id-hashed. Session tokens are random and stored only as SHA-256 hashes.
- **Organizations:** NGO, CSR and individual. The creator becomes owner. Roles are OWNER, ADMIN and MEMBER.
- **Tenant boundary:** non-members receive 404 for any organization resource. Insufficient role returns 403.
- **Verification:** platform reviewers approve or reject organizations. A rejection needs a reason. A decided organization cannot be silently re-decided. Reviewers cannot verify their own organization.
- **NGO profile:** owners and admins edit it. Publication requires verification and lists every blocker at once. Public page at `GET /public/ngos/{id}`, shown only when verified and published.
- **Compliance documents:** private upload (PDF, JPEG, PNG; content-checked; 10 MB default), duplicate refusal per organization, authorized download, stated expiry date (unverified).
- **Document review:** reviewers download, then approve or reject with a required reason. Decisions are immutable (database trigger). History is visible to the organization.
- **Audit:** append-only (database trigger), with correlation IDs. Covers account, organization, verification, profile, document upload, download, review, project and donation actions.
- **NGO projects:** owners and admins create, edit, publish and unpublish projects. Publishing requires verification, same blocker-listing pattern as the profile. Published projects appear in the public feed.
- **Donations:** anyone can donate to a verified, published NGO (optionally to one of its published projects) with a billing address, no account required. A signed-in donor's donations are linked to their account automatically and visible in their dashboard. Donations are append-only (database trigger); money is stored as integer minor units.
- **Verification assist (agentic):** `GET /admin/organizations/{id}/ai-assist` drafts a reviewer-facing summary and flags from the organization's profile and documents. Deterministic by default; calls a model only if `VITA_LLM_API_KEY` is set, and falls back to the deterministic draft on any failure. It is read-only and never decides -- the admin still approves or rejects.
- **Frontend (Next.js):** public landing with a live NGO/project feed and donate links, donate flow (no account), register, sign in, workspace with donation history, organization page, profile editor, projects page, donations-received page, documents page, public NGO page, verification queue (with the AI-assist panel) and document review queue.

Since that list was written the platform also gained:
- CSR opportunities, eligibility, fit scores and shortlists;
- proposals with admin pre-screen, CSR approval, commitments and a finance ledger;
- delivery milestones and receivables;
- public campaigns with admin review;
- payments (Razorpay, sandbox mode without keys);
- 80G certificates;
- PAN verification;
- messaging and an inbox;
- notifications and email;
- admin intelligence.

`docs/COMPLETE_SYSTEM_OVERVIEW.md` describes them.

## Not yet built
- Email verification, and invitations that the invited person accepts (findings F7, F11, F37 and F47 are
  closed as accepted risks until these exist; see `docs/SECURITY-STATUS.md`).
- An agreed change to a confirmed delivery plan (spec R16).
- Password reset.
- Cookie-based sessions.
- A live Razorpay adapter beyond signature checks.
- Field evidence and outcomes.
- Automated browser tests.

## Backend setup

Requires Python 3.11.13+ (CI tests 3.11) and PostgreSQL 16.

```bash
createdb vitainspire_dev && createdb vitainspire_test
cd backend
cp .env.example .env          # then edit: real credentials stay local, never committed
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
alembic upgrade head           # schema comes only from migrations
uvicorn app.main:app --reload  # http://localhost:8000/docs
python -m pytest -q            # runs against vitainspire_test; refuses any other database
```

Configuration is read from environment variables with the `VITA_` prefix. There is no default database URL: a missing setting fails at startup.

| Variable | Required | Purpose |
|---|---|---|
| `VITA_DATABASE_URL` | yes | SQLAlchemy URL for PostgreSQL |
| `VITA_STORAGE_DIR` | yes | Private document storage. Must be outside the repository and any web-served folder |
| `VITA_SESSION_TTL_HOURS` | no (168) | Session lifetime |
| `VITA_MAX_UPLOAD_BYTES` | no (10485760) | Upload size limit |
| `VITA_LLM_API_KEY` | no | Enables live model calls for the AI drafts. Unset means deterministic output only -- every feature works either way. The provider is split today (see `docs/SECURITY-STATUS.md`, "Known limitations") |
| `VITA_LLM_MODEL` | no (`nvidia/nemotron-3.5-lightning:free`) | Model id, when a key is set |
| `VITA_LLM_PROVIDER` | no (`openrouter`) | Provider label for the proposal-drafting calls |
| `VITA_ADMIN_BOOTSTRAP_TOKEN` | no | Unset by default. Enables `POST /admin/bootstrap` to grant the first platform admin on hosts with no DB shell access -- see Deployment |
| `VITA_TRUSTED_PROXY_HOPS` | no (0) | How many proxies you control sit in front of the API. Rate limits read the client IP from that position, counted from the right, in `X-Forwarded-For`. **Must be set behind a proxy** -- see Deployment |
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` | for real payments | Razorpay API keys. Without the secret, `/payments/verify` runs in sandbox mode (spec D2) and must not take real money |
| `RAZORPAY_WEBHOOK_SECRET` | for webhooks | The secret configured on the Razorpay webhook. Unset means the webhook answers 503 |
| `EMAIL_PROVIDER` | no (`mock`) | `mock` records emails without sending; `sendgrid` sends through SendGrid |
| `SENDGRID_API_KEY` | with `sendgrid` | SendGrid API key |

The `RAZORPAY_*`, `EMAIL_PROVIDER` and `SENDGRID_API_KEY` settings are read from the process environment only, not from `backend/.env`.

### Migrations

- Revisions run from `0001_baseline` to `0023_money_totals_bigint` (see `backend/migrations/versions/`). The first three: `0001_baseline` (foundation schema), `0002_profiles_documents_review` (profiles, documents, review decisions, `verified_at`, append-only triggers, and a backfill of `verified_at` from the audit trail), `0003_projects_and_donations` (NGO projects, donations, append-only trigger on `donations`).
- Apply: `alembic upgrade head`. Check for model drift: `alembic check` (must print "No new upgrade operations detected"; CI fails otherwise). The models describe what the released migrations built: change the schema with a new revision, never by editing a model alone.
- Verified on 2026-10-13: upgrade, downgrade to `0001_baseline`, and upgrade again on a freshly created database. `0003` verified the same way down to `0002`.
- Before running `0002` on a shared database: take a backup, and confirm no application is writing to `organizations` during the migration.
- Production must revoke `TRUNCATE` and DDL from the application role (see ADR-0003).

### Operator actions

Platform administrators are granted only from the command line, and the grant is audited:

```bash
python -m app.cli grant-platform-admin <email>
```

### Local demo data

`scripts/seed_demo.py` populates `vitainspire_dev` with fictional NGOs, donors and donations through
the real API, so the platform isn't empty while you look at it locally. It refuses to run against
anything other than a database literally named `vitainspire_dev`. Never run it against a shared or
production database -- it is for a developer's own machine only.

```bash
# with the API already running on http://127.0.0.1:8000
python scripts/seed_demo.py
```

No API route can set `is_platform_admin`.

## Frontend setup

Requires Node 22+.

```bash
cd frontend
npm ci
npm run typecheck
npm run build
VITA_API_URL=http://localhost:8000 npm run start   # http://localhost:3000
```

The browser calls `/api/*`, which Next forwards to the backend. The session token is kept in `sessionStorage` for now (see ADR-0002). This must change to HttpOnly cookies before any shared environment.

## Deployment (free tier: Vercel + Render)

Split hosting: the frontend on Vercel, the backend + Postgres on Render. Both have a free tier,
suitable for a demo, not for anything handling real user data at scale -- see the caveats below.

**Backend (Render)**

1. In the Render dashboard: **New > Blueprint**, point it at this repo. Render reads
   [`render.yaml`](render.yaml) at the repo root and provisions a free web service
   (`imparency-backend`, rooted at `backend/`) plus a free Postgres database automatically.
2. Once created, open the `imparency-backend` service > **Environment**, and add
   `VITA_LLM_API_KEY` yourself (optional -- without it, verification-assist falls back to a
   deterministic draft, see `app/ai/assist.py`). It's deliberately left out of `render.yaml` so
   the key is never committed.
3. Deploy. The start command runs `alembic upgrade head` before starting the server, so the
   schema builds itself on first deploy -- no separate migration step needed, and no demo data is
   seeded (production never carries fixtures presented as real activity, see `CLAUDE.md`).
4. Note the service's public URL (`https://imparency-backend.onrender.com`-style) -- the frontend needs it next.

**Frontend (Vercel)**

1. **Import Project** from this repo. When asked for the **Root Directory**, set it to `frontend`
   -- this is a monorepo, Vercel needs to know not to build from the repo root.
2. Add one environment variable: `VITA_API_URL` = the Render backend URL from above (no
   `NEXT_PUBLIC_` prefix -- it's read server-side in `next.config.mjs`, the browser never sees it
   directly, it only ever calls same-origin `/api/*`).
3. Deploy. Framework preset (Next.js), build command, and output directory are auto-detected.

**First platform admin**

There's no seeded admin account and no self-service way to become one -- that's deliberate
(see `app/cli.py`): admin power requires infrastructure access, not an app account. Normally
you'd run `python -m app.cli grant-platform-admin <email>` with
`VITA_DATABASE_URL` pointed at the database. Render's **free tier has no shell/SSH access**
(that needs a paid plan), so for a free-tier deploy, set `VITA_ADMIN_BOOTSTRAP_TOKEN` yourself in
the `imparency-backend` service's **Environment** tab (any value you choose, not in `render.yaml`,
not shared anywhere) and register the account you want to promote through the normal `/register`
flow, then:

```bash
curl -X POST https://<your-render-url>/admin/bootstrap \
  -H "Content-Type: application/json" \
  -d '{"email": "you@example.com", "token": "<the value you set>"}'
```

The endpoint refuses every request until that env var is set, and is meant to be used once; there's
no way to call it again usefully once your admin account exists (nothing stops it being called
again, but there's also no reason to -- rotate or remove the token afterward if you want it closed).

**Free-tier caveats** (read before treating this as more than a demo link):

- Render's free web service has an **ephemeral disk** -- anything written to `VITA_STORAGE_DIR`
  (uploaded NGO compliance documents, PAN proofs) is lost on every redeploy or restart. A
  persistent disk is a paid Render add-on.
- Render's **free Postgres database expires 90 days** after creation and is not auto-renewed.
- Render's free web service **spins down after inactivity**; the next request pays a cold-start cost.
- Vercel's **Hobby plan is for personal/non-commercial use** per its terms -- a real product deploy
  should be on Vercel Pro.
- The `sessionStorage` token and local-disk storage gaps noted above and in "Known gaps" still
  apply; this deployment doesn't fix them, it just gets the app reachable at a URL.

**Rate limiting behind proxies (required)**

Login, registration, messaging, uploads, geocoding and website fetching are rate limited per client IP
(`backend/app/ratelimit.py`). Behind a proxy the TCP peer is the proxy, so with the default
`VITA_TRUSTED_PROXY_HOPS=0` every user shares one bucket. Login and registration would then be limited for
the whole site at once. Set it to the number of proxies **you control** in front of the API:

- `1` when clients call the backend directly through Render's router.
- `2` when every request comes through the Vercel `/api/*` rewrite and then Render's router.

Entries to the left of the trusted ones are client-supplied and ignored, so too high a value lets a caller
pick its own key. Too low a value merges callers into one bucket. If the backend is reachable both directly
and through Vercel, the safe choice is to make it reachable only through Vercel. Counters are per process:
run one instance (`docs/SECURITY-STATUS.md`, "Before going live").

**Payments**

Set `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` and `RAZORPAY_WEBHOOK_SECRET` in the Render dashboard (they are
`sync: false` in `render.yaml`, never committed). Without them, payments run in sandbox mode, for demos only.

## Tests

- `python -m pytest -q` (backend, 754 tests, a few minutes). Covers authentication, tenancy and roles, verification and reviews, public visibility, documents and uploads, projects, campaigns, donations, payments and webhooks, 80G receipts, proposals and commitments, delivery, messaging and the inbox, rate limits, safe website fetching, AI output guards, the audit chain, and database-level append-only enforcement.
- `npm run typecheck` and `npm run build` (frontend). No automated browser tests yet.
- CI (`.github/workflows/ci.yml`) runs the backend tests, `alembic check`, and the frontend typecheck and build.
- The frontend's three fonts are stored in `frontend/app/fonts` and loaded with `next/font/local`, so the build needs no network access to Google Fonts. Don't switch back to `next/font/google`: on CI it kept failing with `Cannot read properties of null` whenever Google served a font URL with no file extension.

## Known gaps (summary)

Details are in `docs/SECURITY-STATUS.md`, under "Before going live" and "Known limitations". The main items:

- No email verification or invitations. Registration still reveals whether an email is registered (409),
  limited to 20 attempts per IP per hour.
- Session token in `sessionStorage` (XSS-readable). Cookie migration pending.
- Rate-limit counters are per process, and need `VITA_TRUSTED_PROXY_HOPS` set behind a proxy.
- Document storage is local disk. No encryption at rest beyond filesystem permissions, no malware scanning,
  no retention policy.
- Audit log is append-only per row and per truncate statement, but table owners can still drop it.
  Production needs privilege separation.
