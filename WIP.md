# WIP / Work Log — mpsc-api

Running status + forward plan for this service. Update this file (not
just DEVLOG.md) whenever work here pauses or ships, so the *current*
state and *next* steps are always visible without reading full history.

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
