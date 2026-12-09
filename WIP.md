# WIP / Work Log — mpsc-api

Running status + forward plan for this service. Update this file (not
just DEVLOG.md) whenever work here pauses or ships, so the *current*
state and *next* steps are always visible without reading full history.

---

## Status as of 2026-08-09 (later same day) — Question Bank server-side filtering

**Done — Jabreeze Phase 4, backend slice (india-study-map's biggest bank
only, MPSC Old Questions):** the frontend used to fetch this whole bank
(76,093 questions, ~41MB) in one shot via `/api/mpsc/bank` and filter/sort/
paginate entirely client-side — already caused a tab-freeze once on a
sibling backend's identical full-dump approach. Added, all additive,
`/api/mpsc/bank` untouched:
- `GET /api/mpsc/papers` — all 1,750 papers + a computed `questionCount`,
  no question bodies attached (488KB, not worth paginating).
- `GET /api/mpsc/questions?examType=&post=&year=&paperId=&subject=&difficulty=&type=&search=&sortBy=&sortDir=&limit=&offset=`
  — filtered/paginated list, `{total, questions}`. Shared `_question_filters()`
  helper used by this + facets + sample, so the numbers can't silently drift
  apart between them. `COALESCE(p.year, q.year)` + `LEFT JOIN papers`
  deliberately keeps the ~2,324 paper-less orphan questions visible under a
  year filter while correctly dropping them from an examType/post filter.
- `GET /api/mpsc/questions/facets` — per-dimension counts (7 dimensions),
  each excluding its own active filter (standard faceted-search pattern) —
  verified live: filtering to `subject=history` then asking for the `year`
  facet returns exactly the 5 years history spans, summing to history's own
  152-question total.
- `GET /api/mpsc/questions/sample?...&count=` — `ORDER BY random() LIMIT n`
  on the filtered set, replaces the old "shuffle the entire in-memory array"
  practice-pool pattern; defaults `type` to `mcq` matching prior behavior.
- `GET /api/mpsc/questions/{id}` — single lookup (registered *after*
  `facets`/`sample` in the route table so FastAPI doesn't match those as an
  id first).
- `migrate_v4.sql`: added `year`/`difficulty` indexes (subject/topic and
  full-text search already had them from earlier work). No `type` index —
  verified live, 100% of rows are currently `mcq`, zero selectivity until
  the pending Direct/LDE/Descriptive batches (see Future plan below) land
  real `descriptive` rows.
- Verified live via curl: all 5 endpoints, paper/question counts match
  (1750 papers, 76093 questions), AND-combination across filters is
  correct, facet self-exclusion is correct, `/api/mpsc/bank` still 200s
  unchanged. Committed `60fb0bd`.

**Not done yet, same phase:** the `india-study-map` frontend still calls
the old full-dump `/api/mpsc/bank` — wiring `useMpscData.ts`/`MpscPage.tsx`/
a new `FilterRail.tsx` to these new endpoints (URL-serialized filter state,
real pagination in the Browse tab, sampling in Practice) is the next slice,
tracked in that repo, not here.

---

## Status as of 2026-08-09

**Done — Jabreeze redesign Phase 3 (RBAC extension):**
- Replaced the binary `user`/`admin` role with 6 rank-additive roles:
  `learner < moderator < reviewer < editor < admin < owner` (`auth.py`:
  `RANK`/`CAPS`/`has_cap`/`require_cap`/`capabilities_for`). `require_admin`
  kept as a thin alias (rank >= admin) so nothing outside this repo broke.
- `migrate_v3.sql` applied directly (had to run via `sudo -u postgres
  psql`, not the app's own DB role — `users`/`question_audit_log` are
  owned by `postgres`, not the app role in `mpsc_api.env`). Old
  `role='user'` rows (user1, user2) → `learner`. `gasey` → `owner`
  (the only account with `user.role.assign`); admin1/2/3 stay `admin`
  (lose nothing except assigning others' roles).
- Every `main.py` endpoint that used `require_admin` now uses the
  matching `require_cap(...)` per-endpoint; comment edit/delete/pin
  and report bulk-accept/reject now branch on `has_cap` inline where
  the needed cap depends on the action, not just the route.
- New `POST /api/admin/users/{id}/role` (owner-only, audit-logged as
  `role_assigned` — added to `question_audit_log`'s action CHECK).
  `/api/auth/me` now also returns `capabilities: string[]`.
- Verified live against the running service (minted real JWTs via
  `auth.create_token()` server-side rather than resetting any seeded
  account's password): capabilities correct for owner/admin/learner,
  role-assign 403s for admin1 and 200s for gasey, learner-tier caps
  (comment.create etc.) work for user1, `correction.write`-gated route
  403s for a learner. Committed as `ee9b3d3`.
- **Frontend unchanged on purpose** — `AdminNavMenu`'s `role !== 'admin'`
  gate in the india-study-map repo was deliberately left as-is; wiring
  it to read `capabilities[]` is a separate future pass, not bundled
  with this one.

**Known gap not touched by this phase (still open):** `/api/mpsc/bank`
still has zero server-side filtering/pagination (~41MB single dump) —
see item 4 below. RBAC and that gap are unrelated; don't conflate them.

---

## Status as of 2026-08-06

**Done:**
- Full 73,405-question / 1,899-paper extraction (`mpsc_bank_converted.json`,
  the big PDF-OCR batch — separate lineage from the original 164/6,380
  curated set already in this DB) merged additively into the existing
  `papers`/`questions` tables via `load_into_droplet.py`. No ID
  collisions (old batch uses human-readable slugs, new batch uses hash
  IDs) — the two sets sit side by side, nothing overwritten.
- Live totals: **1,750 papers · 76,093 questions** (was 164 / 6,380).
  Existing 5 user reports + review system untouched.
- `/api/mpsc/bank` (the only endpoint the frontend's `useMpscData.ts`
  calls) now serves the combined set — **no frontend code changes
  needed**, it already pointed here.
- Verified live via curl + `get_page_text` (not screenshot — see
  gotcha below): Library shows 1750/76093, a real practice test loads
  and scores a question from the new batch correctly.

**Known gaps from this load (not yet fixed):**
- 313 papers from the new batch had no parseable `year` and were
  skipped (`papers.year` is NOT NULL here) — the ~2,812 questions
  that referenced them now have `paper_id = NULL` (still browsable/
  practiceable, just not attributable to a specific paper in the UI).
  Fix: backfill a placeholder year (or make the column nullable) and
  re-run the loader for just those.
- Some `year` filter values in the dropdown are garbage ("22", "18")
  — bad OCR/extraction on a handful of source PDFs' year field, not a
  loader bug. Needs tracing back to `mpsc_bank_converted.json`
  generation, not a DB fix.
- No dedup pass between the two batches' *content* (only IDs are
  guaranteed non-colliding) — if the same real exam paper was
  extracted by both the old and new pipelines, it will show twice in
  Library. Not checked for.

**Abandoned this session (don't repeat):**
- Tried standing up a *second*, separate backend on Render.com
  (`mpsc-api` Django app, free tier) instead of using this droplet.
  Rolled all the way back — free tier is 0.1 CPU / 256MB, cold starts
  spin down after inactivity (50s+ first request), and serializing 69K+
  rows per request needed a 6h cache just to be usable. This droplet
  (1 vCPU / 2GB, already running, already the frontend's real source)
  is strictly the better home for this data. The Render project still
  exists (github.com/gasey/mpsc-api, Postgres DB expires 2026-09-05)
  but nothing points to it anymore — safe to delete whenever, or leave
  to expire on its own.
- Also generated a `/api/bank/` endpoint + `Paper` model on that Render
  app before abandoning it — same shape as this droplet's `/api/mpsc/bank`,
  just dead code now on an unused service.

**Tooling gotcha hit repeatedly this session:** the browser-automation
screenshot action was broken for an entire session (timed out on every
site, even example.com) while text-based checks (`get_page_text`,
`read_network_requests`) worked fine. Caused a false "page is frozen"
diagnosis that triggered an unnecessary rollback earlier in the session.
**If a page looks frozen during testing, verify with get_page_text /
curl before concluding it's a real bug** — don't trust screenshot alone.

---

## Future plan

1. **Backfill the 313 skipped papers** (missing year) so their ~2,812
   orphaned questions get proper paper attribution back.
2. **Investigate cross-batch duplicates** between the original
   164/6,380 curated papers and the new 1,899/73,405 batch — spot-check
   by `exam_name`+`year`+`paper_subject`, not just ID, since IDs can
   never collide by construction.
3. **Fix the garbage year values** ("22", "18") at the extraction
   source if that pipeline is ever rerun; otherwise a one-off SQL
   cleanup here.
4. **Payload size**: `/api/mpsc/bank` now returns ~41MB in one shot.
   Worked fine in this session's testing (droplet has real CPU, unlike
   Render's free tier), but if the question count keeps growing
   (Direct/LDE/Descriptive extraction batches are still pending per
   the india-study-map extraction-progress notes), this endpoint will
   eventually need pagination or a slimmer "list" shape + per-question
   detail fetch, rather than one ever-growing dump.
5. **Delete or let expire the abandoned Render project** once confirmed
   nothing references it (check india-study-map git history for any
   stray `onrender` references before deleting).

---

*Keep this file's "Status as of" date current. Append, don't rewrite
history — move stale "Future plan" items into a dated Status block
once done, same as DEVLOG.md's convention.*
