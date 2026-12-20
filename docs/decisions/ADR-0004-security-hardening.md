# ADR-0004 — Security hardening after the 2026-12 review

Status: Accepted
Date: 2026-12-20

## Context
A whole-repository security review reported 54 findings, listed in [SECURITY-STATUS.md](../SECURITY-STATUS.md).
They clustered into a few root causes, not 54 separate bugs:
- rules re-derived in each router;
- trust in identifiers and in "the first org the user belongs to";
- unbounded work that anonymous callers could trigger;
- AI prompts built from user text.

These decisions fix the causes, so new features inherit the fix.

## Decisions
1. **Owner-only records answer 404 to everyone else.**
   - Applies to a receipt, a payment and a recurring donation, as well as org resources for non-members.
   - The donor or a platform admin may see them; anyone else gets the same 404 as an unknown id.
   - An email that matches is never proof of ownership; only `donor_user_id` is.
2. **Visibility rules live in one module.** `app/domain/visibility.py` defines:
   - which NGOs are public;
   - which campaigns are public, and so may take money or be shared;
   - which proposal statuses a funder may see.

   Routers import these definitions and never restate them.
3. **The acting organization is named, never inferred.** Anyone who manages an org can add any registered
   user to it. So "the first NGO or CSR org this user belongs to" can be an org the user never chose.
   - A route that acts for an org takes its id and checks membership; or
   - it derives the side from membership of the record's own orgs (a proposal's NGO or funder).
4. **Money has one ceiling, and totals are 64-bit.**
   - `MAX_DONATION_MINOR` (₹10 lakh) in `app/domain/money.py` bounds every donation and payment schema.
   - Running totals (`campaigns.amount_raised`, `recurring_donations.total_amount_paid`) are BIGINT.
   - They are incremented in SQL under a row lock on the payment.
   - Only a completed payment changes a public total; a pledge never does.
5. **A proposal is funded once, per family.** Commitments are unique per version row in the schema. The
   once-per-proposal rule is enforced in `routers/proposals.py` under a row lock:
   - no revision after approval;
   - no approval of a superseded version;
   - no approval if any other version is funded.
6. **80G certificates have one issuing path.** `issue_tax_receipt()` in `app/domain/receipts.py`:
   - is the only way a certificate is made, whether automatically or on request;
   - prints the donor's reviewer-approved PAN only;
   - requires an NGO with a current approved Section 80G document and an 80G number;
   - serializes numbering with an advisory lock.
7. **Rate limiting is in-process and keyed explicitly.**
   - `app/ratelimit.py` is a fixed-window limiter. It needs no new dependency, which is enough for the
     single-process deployment.
   - Client IP comes from `VITA_TRUSTED_PROXY_HOPS`, counted from the right of `X-Forwarded-For`.
   - Limits that should count only failures (login) check with `refuse_if_exhausted()` and count with
     `enforce()`.
   - Moving to several processes means swapping the store behind `limiter.hit()`.
8. **Server-side fetching of user URLs has one door.** `app/services/safe_fetch.py`:
   - resolves and vets the address on every connection, and every redirect hop;
   - dials only public addresses, over https on port 443;
   - caps size and time, and parses off the event loop.
9. **Request bodies are bounded before parsing.**
   - `BodySizeLimitMiddleware` refuses oversized bodies, chunked ones included.
   - Upload routes authenticate before the multipart body is read.
   - Stored-but-unreviewed files are capped per user and per org.
10. **User text reaches a model as data, and the reply is checked.**
    - Instructions go in the system prompt.
    - User-controlled values go in as escaped JSON inside delimiters.
    - The reply must match a strict shape and content rules, or the deterministic output is used.
    - AI output stays a draft for a human, as CLAUDE.md requires.
11. **Funders must be verified to act.** Publishing an opportunity, shortlisting and approving a proposal
    need a platform-verified CSR org, mirroring the NGO verification gates.
12. **The audit chain is serialized.** `record_audit` takes a transaction-scoped advisory lock before reading
    the previous hash, so concurrent writers cannot fork the chain.
13. **Released migrations are the source of truth for the schema.**
    - Models were aligned to what migrations 0001–0023 built, with no schema change.
    - CI runs `alembic check`, so a model edit without a migration fails the build.
14. **Dependencies.**
    - fastapi 0.141 and starlette 1.x, past CVE-2025-54121 and later advisories.
    - pypdf 6.x.
    - Python 3.11.13 or later (the html.parser fix for CVE-2025-6069).
    - No new runtime dependency was added. fastapi 0.141 pulls in `annotated-doc`, a small pure-Python
      package.

## Consequences
- Some API contracts changed. Callers see:
  - 401 instead of data on receipt and payment reads;
  - 404 instead of 422 for campaigns that are not public;
  - 202 instead of 201 on member adds;
  - 429 on rate-limited routes;
  - 413 on oversized bodies.

  The frontend was updated where it calls these routes.
- `VITA_TRUSTED_PROXY_HOPS` must be set correctly in every deployment behind a proxy. Otherwise all clients
  share one rate-limit bucket (too strict), or a client can choose its own key (too loose).
- Four findings (F7, F11, F37, F47) are closed as accepted risks. Their harmful effects are fixed; what
  remains needs email verification and invitations, which are new functionality and out of scope.
- The branches that made these changes exceeded the ~400-line PR guideline, because they followed the
  review's clusters. Auth, tenancy, consent and finance changes still need peer review per CLAUDE.md. Review
  them commit by commit; each commit message names its findings.
