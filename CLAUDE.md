# emd-finder

Internal web app that surfaces exact match domain (EMD) and partial match domain (PMD) opportunities: seed keywords → keyword discovery → collapse each keyword into a one-word domain candidate → check availability → attach monthly search volume → register link.

For workspace-wide context (dir map, end-to-end content data flow), see `~/.claude/CLAUDE.md`.

## Running the app

```bash
cd /Users/tro/dev/emd-finder
pip install -r requirements.txt        # first time only
uvicorn app:app --port 6060 --reload
```

Then open http://localhost:6060

**Requires the keyword-research app running on port 7070** — keyword discovery is delegated to it (`POST /api/discover/start` etc.). Start it with `cd ~/dev/keyword-research && uvicorn app:app --port 7070`.

## File structure

```
app.py               — FastAPI server: routes, in-memory job store (1-hour TTL), find-job orchestration
domain_finder.py     — candidate generation, intent/local filters, availability (DoH + RDAP), KE volume
static/index.html    — Single-page UI (vanilla JS + Pico.css CDN)
data/us_cities.txt   — US city gazetteer for the local filter (GeoNames, pop ≥ 15k)
jobs/                — finished job results persisted as JSON (survive --reload restarts; 7-day TTL)
.msv_cache.json      — MSV disk cache: keyword volumes are never paid for twice within 30 days
.ke_credits.json     — last-known Keywords Everywhere balance + timestamp
requirements.txt     — fastapi, uvicorn, requests, python-dotenv
```

## Pipeline (one "find" job)

1. **Discovery** — proxied to keyword-research app; its SSE progress events are relayed into this app's job stream. Malformed Suggest artifacts (query fused with suggestion, e.g. `flooring laminate flooring` — detected by a repeated non-stopword token, with an exception for `wall to wall`-style idioms) are always dropped right after.
2. **Intent filter** (on by default, UI toggle) — drops informational keywords before any credits are spent: leading question words (`what/how/can/is…`), trailing `?`, and phrases like `how to`, `diy`, `tutorial`, `guide`, `tips`, `ideas`, `meaning`, `reddit`. Word lists live in `domain_finder.py` (`INFO_LEAD_WORDS` / `INFO_PHRASES`). Seeds are exempt.
3. **Local filter** (off by default, UI toggle) — keeps only keywords with a geographic signal: US city (gazetteer at `data/us_cities.txt`, GeoNames cities ≥15k population, minus `CITY_STOPLIST` ambiguous names), US state name, safe state abbreviation, metro nickname (`EXTRA_PLACES` — also holds Saudi cities for the Umrah project), or a "near me"-style phrase. Matches 1–3 word spans. Seeds are exempt.
4. **Volume** — Keywords Everywhere API for **all** remaining keywords (1 credit/keyword, 100 keywords/request), served from the 30-day disk cache first (`.msv_cache.json`, keyed `country|keyword`) so repeat keywords cost nothing. Skipped with a warning if `KEYWORDS_EVERYWHERE_API_KEY` is unset.
5. **Rank & cap** — keep the top `max_keywords` (UI field, default 200) by MSV; seeds always survive the cut. Without MSV data, falls back to discovery order.
6. **Candidates** — each kept keyword is lowercased and stripped of non-alphanumerics (`best umrah hotels` → `bestumrahhotels`), deduped on the collapsed form, crossed with the selected TLDs. Skips collapsed names shorter than 3 or longer than 63 chars.
7. **Availability** — per domain: Google DNS-over-HTTPS NS lookup (resolves ⇒ taken), else RDAP straight at the TLD's registry (endpoint resolved once from IANA's bootstrap file, `rdap.org` fallback for unmapped TLDs; 404 ⇒ available, 200 ⇒ taken, else unknown). Free, keyless, 8 threads, up to 3 retries on 429 honoring `Retry-After`.

### Exact-list mode

`expand: false` on `/api/find/start` (UI: "Skip keyword discovery" checkbox) skips
step 1 entirely — only the exact seed list is checked. Filters no-op (seeds are
exempt everywhere); MSV still respects its own toggle.

### Results sections

Every candidate carries `is_seed` / `seed_order`. The UI splits results into
"Your keywords" (seeds, input order) and "Discovered keywords" (MSV descending);
either section hides when empty. The CSV sorts seeds-first (input order), then
discovered by available + MSV.

### Match classification (relative to the seed keywords)

- `exact` — collapsed keyword equals a collapsed seed → true EMD for the seed
- `partial` — collapsed keyword *contains* a seed (`cheapumrahhotels` ⊃ `umrahhotels`) → PMD
- `related` — suggest-discovered keyword that doesn't contain any seed (still an EMD for *its own* keyword)

## API routes

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/ke/credits` | Key configured? + last-known KE balance (cached in `.ke_credits.json` after every volume fetch; KE has no free balance endpoint) |
| POST | `/api/ke/credits/refresh` | Probe the live KE balance — costs 1 credit |
| GET | `/api/serpapi/account` | SerpAPI balance, proxied from keyword-research (free; discovery doesn't consume SerpAPI credits) |
| POST | `/api/find/start` | Start a find job → `{job_id}` |
| GET | `/api/jobs/{id}/stream` | SSE progress stream |
| GET | `/api/jobs/{id}/result` | JSON result when done |
| GET | `/api/jobs/{id}/download` | CSV download (available first, MSV desc) |
| POST | `/api/jobs/{id}/cancel` | Request cancellation (also cancels the remote discovery job) |

Result row: `{domain, keyword, tld, match, available, msv, cpc, competition, register_url}`. `register_url` points to Namecheap's registration search (`namecheap.com/domains/registration/results/?domain=…`).

## UI (static/index.html)

Inputs mirror the keyword-research app: seed-keywords textarea (one per line), `gl`/`hl`, mode (simple/recursive), "Top keywords to check (by MSV)" (default 200), TLD checkboxes (.com default; .net/.org/.co/.io/.ai), and three toggles: exclude informational (on), local only (off), fetch MSV (on).

Header shows credit balances: KE last-known balance with timestamp + a "refresh (1 credit)" probe link, and SerpAPI searches left (proxied; purely informational — **this app never spends SerpAPI credits**, discovery scrapes Suggest for free; SerpAPI is only consumed by keyword-research's clustering).

Results table (sorted MSV desc, nulls last): Domain | Keyword | MSV | CPC | Match badge | Availability | Register button (available rows only). Filters: Availability dropdown (Available only default / Taken only / Unknown only / All) and Match dropdown. Taken domains link to the live site (competitor intel). CSV download includes all rows regardless of filters.

## APIs consumed

| API | Used for | Auth | Cost |
|---|---|---|---|
| keyword-research app (`:7070`) | keyword discovery (proxied job + SSE relay) | none | free (Suggest scraping) |
| Keywords Everywhere `POST /v1/get_keyword_data` | MSV/CPC/competition | Bearer key in `.env` | 1 credit/keyword; balance only reported in this response's envelope — **no free balance endpoint exists** (guessed URLs 404) |
| Google DNS-over-HTTPS (`dns.google/resolve`) | fast "is it registered" pre-check | none | free |
| RDAP at each TLD's registry (via IANA bootstrap `data.iana.org/rdap/dns.json`) | authoritative availability | none | free |

## Key decisions & gotchas (why things are the way they are)

- **MSV is fetched before availability, for all keywords** (user decision 2026-07): the original design checked availability first and only priced available domains, which effectively sampled 200 keywords in discovery order (digit-prefixed suggests first) instead of the 200 *most searched*. Order is now discover → filter → price → rank → check.
- **Filters run before the volume fetch** so excluded keywords never consume KE credits.
- **RDAP must hit the registry directly, not `rdap.org`**: rdap.org 302-redirects to the registry, and under 8-thread load Verisign rate-limits, which returned "unknown" for genuinely *available* domains (the worst failure mode — missed opportunities). Registry endpoints come from the IANA bootstrap file, cached in-process.
- **Job results persist to `jobs/*.json`**: a `--reload` restart mid-run once wiped the in-memory store after the user had spent ~4.8k KE credits, with "Done" shown but nothing displayable. Never rely on the in-memory store alone; the MSV cache exists for the same reason.
- **Suggest artifacts** (`flooring laminate flooring`) are filtered here, *not* fixed in keyword-research — raw suggests may still be wanted there; this app is the opinionated consumer.
- **Seeds are exempt from every filter and cap** — their own EMDs are the headline check.
- **Local-filter stoplist tradeoff**: city names that are common words (Mobile, Normal, Orange, Mission…) are stoplisted to avoid false positives; `orange county` is re-added via `EXTRA_PLACES`. Gazetteer floor is 15k population — regenerate from GeoNames `cities5000` if tiny-market keywords matter later.
- **Most aggressive informational tokens**: `guide`, `tips`, `ideas` also kill borderline-commercial terms (`flooring buying guide`). First candidates to remove from `INFO_PHRASES` if the filter over-prunes.
- **KE country support is narrow** (`KE_COUNTRIES`): unsupported `gl` values silently fall back to global volumes.

## Environment

- Python venv: `~/virtualenvs/emd-finder` (already on PATH; has fastapi/uvicorn/requests/dotenv/beautifulsoup4).
- API keys in local `.env` (present, not committed anywhere): `KEYWORDS_EVERYWHERE_API_KEY`, `KEYWORD_RESEARCH_URL` (default `http://localhost:7070`). SerpAPI's key lives in keyword-research's own `.env`; this app only proxies.
- **Not a git repo yet** (as of 2026-07-31); siblings live on private GitHub (`luffyofproduct/*`) — init + first commit is pending user go-ahead.

## Project scope

This repo is a **standalone app**. Don't bleed in concerns from sibling apps (`serp-score`, `keyword-research`) or systems (`content-pipeline`). Keyword discovery stays in keyword-research; this app only consumes its HTTP API.

---

# Behavioral guidelines

These reduce common LLM coding mistakes. Bias toward caution over speed; for trivial tasks, use judgment.

## 1. Think before coding

Don't assume. Don't hide confusion. Surface tradeoffs.

- State assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them — don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

## 2. Simplicity first

Minimum code that solves the problem. Nothing speculative.

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

## 3. Surgical changes

Touch only what you must. Clean up only your own mess.

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it — don't delete it.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: every changed line should trace directly to the user's request.

## 4. Goal-driven execution

Define success criteria. Loop until verified.

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan, with a verify-step per item:

1. [Step] → verify: [check]
2. [Step] → verify: [check]
3. [Step] → verify: [check]

Strong success criteria let you loop independently. Weak criteria ("make it work") require constant clarification.

**These guidelines are working if:** fewer unnecessary changes in diffs, fewer rewrites due to overcomplication, and clarifying questions come before implementation rather than after mistakes.

(Adapted from forrestchang/andrej-karpathy-skills, MIT.)
