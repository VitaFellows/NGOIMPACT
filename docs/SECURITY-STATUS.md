# Security status

Last updated: 2026-12-20. Decisions behind these fixes: [ADR-0004](decisions/ADR-0004-security-hardening.md).

A whole-repository security review on 2026-12-19 reported 54 findings: 3 high, 25 medium and 26 low.
This page records what happened to each one and what else was fixed along the way.
The raw report is not in the repository.

**Status: closed on 2026-12-20.** Every finding is either fixed or closed as an accepted risk:
- **Fixed: 50.** One of them, F19, has a limit noted in the table.
- **Accepted risk: 4 (F7, F11, F37, F47).** Their harmful effects are fixed. What remains can only be
  removed by email verification and invitations. Those are new functionality, out of scope for this
  security work.

## How to keep it this way

- Every org-scoped route calls `require_membership`. A non-member gets 404, never 403. A record that only its
  owner may see (a receipt, a payment, a recurring donation) gets the same 404 for everyone else. See
  `_payment_for_viewer_or_404` in `app/routers/payments.py` and `_receipt_for_viewer_or_404` in
  `app/routers/social_receipts.py`.
- Anything public goes through `app/domain/visibility.py`:
  - `PUBLIC_NGO_FILTER`: the NGO is verified and has published its profile.
  - `PUBLIC_CAMPAIGN_STATUSES` and `public_campaign()`: the campaign has a public status and its NGO is
    public.
  - `CSR_VISIBLE_PROPOSAL_STATUSES`: the proposals a funder may see.

  Do not re-derive these rules in a router.
- Server-side fetching of a user-supplied URL goes through `app/services/safe_fetch.py` only. Never call
  `httpx` on a user's URL directly.
- Text a user controls goes to a model as delimited data, and the reply is checked before use. See
  `app/ai/fit.py` and `app/ai/document_assist.py`. Model output is a draft; a human decides.
- Anything an anonymous or newly registered user can trigger repeatedly is rate limited through
  `app/ratelimit.py`.
- Audit rows are staged before the commit of the action they record (`record_audit` never commits).
- CI runs the backend tests, `alembic check`, and the frontend typecheck and build. A model change without a
  migration fails the build.
- Before a release, run `pip-audit` against the backend environment, and `npm audit` and
  `npm audit signatures` in `frontend/`. New versions must be at least two weeks old (ADR-0002).

## Findings

| ID | Area | Status | What changed |
|---|---|---|---|
| F1 | Website fetch | Fixed | All user-URL fetching goes through `safe_fetch`. The host is resolved and checked on every connection; only public addresses are dialled, over https on port 443. Every redirect is re-checked, with at most 5. |
| F2 | Payments | Fixed | The Razorpay webhook needs a valid `X-Razorpay-Signature` (HMAC of the raw body). Without `RAZORPAY_WEBHOOK_SECRET` it answers 503. Webhook changes are audited, and a late failure no longer undoes a completed payment. |
| F3 | Website fetch | Fixed | Bodies are capped (1 MiB on the wire, 512 KiB decoded), with a 10 s deadline. Parsing is bounded and runs off the event loop. |
| F4 | Receipts | Fixed | `POST /receipts/generate` needs a login and is limited to the donor or a platform admin. It goes through the same domain gate as automatic issuance. |
| F5 | Website fetch | Fixed | `POST /ngo/generate-about` uses `safe_fetch`. |
| F6 | Campaigns | Fixed | Public campaign routes show LIVE campaigns of public NGOs only. Any other `status_filter` is 422. |
| F7 | Orgs | Accepted risk | Adding a member answers a uniform 202 and reveals nothing about the account. A forced membership can no longer act or file messages for the person (F22, F87), and they can leave (F37). Being added without consent remains; removing it needs invitations. |
| F8 | Profiles | Fixed | `extract-website` needs a login plus OWNER or ADMIN membership. |
| F9 | Donations | Fixed | One cap, `MAX_DONATION_MINOR` (₹10 lakh) in `app/domain/money.py`, applies to every donation and payment schema. Campaign totals are BIGINT. |
| F10 | Auth | Fixed | Login is limited per IP (30 a minute) and per email (10 failures per 15 minutes). The per-email check runs before any Argon2 work. |
| F11 | Auth | Accepted risk | Registration is limited to 20 per IP per hour. The 409 for an existing email remains; a uniform reply needs email verification. |
| F12 | Receipts | Fixed | The request carries no PAN. The certificate prints the donor's reviewer-approved PAN, or the request is refused. |
| F13 | Payments | Fixed | Same cap as F9. |
| F14 | Auth | Fixed | Argon2 runs in at most 4 process-wide slots. When none frees up within 10 s, the answer is 503. |
| F15 | Uploads | Fixed | Limits on files waiting for review, per user and per organization; 20 uploads per hour per user; uploads refused when the disk would fall below 100 MB free. |
| F16 | Geocoding | Fixed | `GET /geocode` needs a session, is rate limited per IP and per user, and is cached and spaced towards Nominatim. |
| F17 | Website fetch | Fixed | `suggest-from-website` uses `safe_fetch`. The three fetch routes share a limit of 10 a minute per user. |
| F18 | Messaging | Fixed | Per user, per hour: 10 new threads and 60 messages (staff: 100 and 600). |
| F19 | Document assist | Fixed, one limit | pypdf runs with tight decompression limits and page and character caps. Parse errors fall back to the rule-based summary. Limit: a single page has no hard time cutoff, because that would need a subprocess. |
| F20 | Donations | Fixed | Same cap as F9. |
| F21 | Uploads | Fixed | `BodySizeLimitMiddleware` refuses oversized bodies (413) before parsing. Upload routes check the login before the body is read. |
| F22 | Messaging | Fixed | The organization a message is filed under is named explicitly (`as_org_id`) and checked, never guessed. |
| F23 | Matching | Fixed | Fit-score recompute is throttled per opportunity and per CSR org. |
| F24 | Orgs | Fixed | `GET /orgs/public/ngos` returns public NGOs only, without review fields. |
| F25 | Inbox | Fixed | The inbox is paged and aggregated in SQL; message bodies are never loaded. |
| F26 | Inbox, proposals | Fixed | The funder sees a proposal (inbox, messages, timeline) only after the platform pre-screen has cleared it. |
| F27 | Auth | Fixed | Sign-out calls `POST /auth/logout`, which revokes the server session. |
| F28 | Campaign review | Fixed | Campaign decisions are audited in the same transaction. |
| F29 | Campaign review | Fixed | Decisions need a platform admin who is not a member of the campaign's NGO, and a PENDING_REVIEW campaign. |
| F30 | Campaigns | Fixed | Submit-for-review needs OWNER or ADMIN. |
| F31 | Admin | Fixed | Dismissing or requesting a review is refused (403) for an admin who is a member of that organization. |
| F32 | Admin | Fixed | Shortlist reorder is refused (403) for an admin who belongs to the CSR or to any NGO on the shortlist. |
| F33 | Email | Fixed | Every HTML email body is escaped text. |
| F34 | Dependencies | Fixed | pypdf is now 6.x (`>=6.21.4,<7`). |
| F35 | Audit | Fixed | Hash-chain appends are serialized with a transaction-scoped advisory lock. |
| F36 | Uploads | Fixed | Same as F21. |
| F37 | Orgs | Accepted risk | Members can leave (`DELETE /orgs/{id}/members/me`); the last owner cannot. Consent to being added remains missing, as for F7. |
| F38 | Orgs | Fixed | Same as F24. |
| F39 | Orgs | Fixed | Same as F24. |
| F40 | Delivery | Fixed | Milestones only move forward. The agreed plan cannot be replaced once the commitment is confirmed. Changing an agreed plan is refused (409). |
| F41 | Campaigns | Fixed | Public campaign responses use `PublicCampaignOut`, which has no reviewer notes. |
| F42 | AI | Fixed | Fit explanations: facts go to the model as escaped JSON data; NGO names are not sent; replies are validated, with the deterministic text kept on any failure. |
| F43 | Donations | Fixed | Every "cannot receive donations" case gives the same 404. |
| F44 | Orgs | Fixed | Organization creation is limited to 5 per user per day. |
| F45 | Inbox, proposals | Fixed | Inbox reads are bounded. Proposal messages are paged (`limit`, `before`) and share the per-person message budget. |
| F46 | Campaign review | Fixed | Same as F29. |
| F47 | Orgs | Accepted risk | Member adds reveal nothing. Accounts do not prove email ownership, so an owner granting a role by email cannot tell whose account it is. Owners should confirm with the person before granting ADMIN or OWNER. |
| F48 | Geocoding | Fixed | Same as F16. |
| F82 | Campaigns | Fixed | Unpaid pledges no longer change public totals; only a completed payment does. |
| F83 | CSR | Fixed | Publishing, shortlisting and approving a proposal need a platform-verified CSR org (409 with blockers otherwise). |
| F84 | Receipts | Fixed | An 80G certificate needs a verified NGO with a current, reviewer-approved Section 80G document and an 80G number. |
| F85 | Dependencies | Fixed | fastapi 0.141, starlette 1.x (`>=1.3.1,<2`). |
| F86 | AI | Fixed | Document assist: the title goes to the model as delimited data, and the reply is validated before use. |
| F87 | Opportunities | Fixed | The CSR or NGO org is named explicitly, or must be unambiguous. It is never an unordered pick. |

## Fixed beyond the report

The fixes above turned up these as well. Each is fixed and tested.

- **A proposal could be funded twice.** A commitment was unique per proposal version, not per proposal, so
  an approved proposal could be revised and approved again. Now a revision is refused once any version is
  approved or funded. Approval is refused for a version that is no longer current, or when another version
  is funded. Both routes lock the version row.
- **Receipt and payment reads.** `GET /receipts/{id}`, `GET /receipts/by-payment/{id}` and
  `GET /payments/donation/{id}` returned PAN, name and email to anyone. They are now limited to the donor or
  an admin.
- **`POST /receipts/{id}/send-email`** needed no login and did not send anything. It is now donor or admin
  only, sends through the email provider, and marks the receipt sent only on success.
- **`POST /social/share`** crashed on every call. It is fixed, and works only for public campaigns.
- **Donations and payments** checked only for a LIVE campaign. They now use `public_campaign()`.
- **Payment completion** locks the payment row and adds to totals in SQL, so no double counting and no lost
  update.
- **Receipt numbers** are serialized with an advisory lock, so there are no duplicates under concurrency.
- **Recurring donations:** pause, resume and cancel are limited to the donor or an admin, and pause and
  resume are audited.
- **Models now match the released migrations,** so `alembic check` passes and runs in CI.
- **Dev and build tools.** pytest is now `>=9.0.3,<10` (PYSEC-2026-1845, a predictable temp directory
  on shared hosts). The setuptools build requirement is now `>=84.1.0` (GHSA-xmj3-9gf7-h52w, Windows only).
  `backend/requirements.lock.txt` was refreshed from the tested environment. It is a reference snapshot;
  installs use `pyproject.toml`.
- **Next.js 15.5.26 to 15.5.29.** This clears seven advisories, including a critical one: remote code
  execution through the image optimizer. It also fixes cross-client response disclosure in apps that forward
  responses; this app forwards `/api/*` to the backend. 15.5.29 is the newest release that meets the
  two-week rule. Move to 15.5.31 on or after 2026-12-29. This also completes the upgrade that ADR-0002 left
  pending.

## Before going live (configuration, not code)

- **Set `VITA_TRUSTED_PROXY_HOPS`** for the hosting setup (README, "Rate limiting behind proxies"). Without
  it, every client behind the proxy shares one rate-limit bucket.
- **Run one backend instance.** Rate-limit counters live in process memory.
- **Payments stay in sandbox mode** until the live Razorpay integration exists. With no
  `RAZORPAY_KEY_SECRET`, `/payments/verify` accepts any signature (spec D2), so do not take real money.
  - The signature check also differs from Razorpay's: it signs `order_id|<our payment id>`, where Razorpay
    signs `order_id|<razorpay_payment_id>`.
  - `RAZORPAY_WEBHOOK_SECRET` must be set for the webhook to work at all; without it the webhook answers
    503.

## Known limitations (outside this work)

These were not findings of the review. They are recorded so nobody mistakes them for done.

- **Session token in `sessionStorage`** rather than an HttpOnly cookie (ADR-0002).
- **Two moderate npm advisories are accepted** (checked 2026-12-20). semver 7.8.5 (GHSA-rfgr-cjwv-66j6)
  comes in through sharp, under next; the app never passes user input to it. postcss-selector-parser 6.1.4
  (GHSA-rj75-hqrm-r3gf) comes in through tailwindcss and runs only at build time. Both are ReDoS
  (CPU exhaustion from a crafted input), and `npm audit fix` clears them.
- **Document storage is local disk.** There is no encryption at rest beyond filesystem permissions, no
  malware scanning, and no retention rule (ADR-0003, spec D9).
- **Audit table owner can still drop the table.** Production needs a separate migration role (ADR-0003).
- **Upload storage has no cap across accounts.** Per-account limits exist; across accounts, the only cap is
  the disk-free floor.
- **Some money columns are 32-bit and fail above about ₹2.1 crore:**
  - `commitments.amount_minor`
  - `finance_ledger.amount_minor`
  - `receivables.amount_minor`
  - `proposals.budget_requested`
  - `csr_profiles.csr_budget_minor`
- **The LLM provider is split.** Proposal drafting calls OpenRouter; the other AI features call Anthropic.
  Both use one key and one model setting, so with any single key one group falls back to its deterministic
  output. Every feature works without a model.
