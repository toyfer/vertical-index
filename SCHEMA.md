# Schema (vertical-index, schema v2 since P1)

Constants: `schema_version = 2` (catalog, manifest, record), `index_schema = 2`,
`snippet_max_chars = 240` (hard cap; a profile may lower it per
source but never raise it). Machine-readable definitions:
`schema/index-record.schema.json`, `schema/catalog.schema.json`,
`schema/manifest.schema.json` (manifest versions require
`retention` and `profile_id`). The `validate` command enforces the
same rules in code (including ones JSON Schema cannot express, e.g.
`manifest_sha256`, accounting sums, id recomputation,
catalog↔manifest counts/sha, `source.json` mirror equality,
per-record path-prefix checks, complete `retention{}` presence,
`profile_id` recomputation from the allowlist effective profile,
and catalog/manifest `distribution` equality); the test suite
additionally runs a stdlib hand JSON-Schema check over the live
catalog/manifests/records and negative controls.

**Compatibility (v1 → v2).** v2 is a breaking change for record
consumers: records gain `profile_id`, and catalog/manifest/
record `schema_version`/`index_schema` move 1 → 2. Migration is a
pure function of the stored records plus the allowlist effective
profile (`build` and `crawl` stamp `profile_id`, set
`schema_version = 2`, and truncate snippets to the source's
profile cap): record `id`s, URLs, hashes and counts are unchanged
by migration itself. Readers must reject (or explicitly handle)
`schema_version != 2` rather than guessing. `_state/hosts.json`,
`_state/pending-gone.json` and `removals.json` keep their own
`schema_version = 1` (operational state, not published schema);
`_state/conditional.json` is version 1. The allowlist file itself
is `schema_version = 2` (a v1 allowlist with only the legacy fields
still loads: missing defaults/profiles fall back to built-ins).

**2026-12-31 docs revision, implemented as S1 on 2027-01-01:** the
opt-out / auto-discovery direction (DESIGN §11) now has its S1 slice
in code (`scripts/prospect.py`), but the **published record schema
stays v2**: no record, catalog or manifest fields changed, no
`schema/*.json` file changed, and `validate` still enforces v2
exactly (plus the new candidates-state checks). What S1 adds is
operational state only — `_state/candidates.json`
(own `schema_version: 1`, like `_state/hosts.json`) and the curated
frontier config `config/frontiers.json` — following the candidate
shape sketched in the v3 proposal below. The v3 *record* fields
(`license_status`/`page_type` on records, mosaic accounting in
manifests) remain **not implemented**; see the banner below and the
"S1 auto-discovery state" section further down for exactly what
landed. Do not write v3 records today.

## Proposed schema v3 (candidate pool implemented in S1; record fields still proposed)

> Status: **partially implemented** (DESIGN §11.5 is the summary;
> this section is the detailed sketch). Implemented since S1: the
> candidate pool (`_state/candidates.json`, operational
> `schema_version: 1` — see "S1 auto-discovery state" below),
> `max-snippet` enforcement in the crawler, trial-only mosaic
> accounting, and auto-generated v2 allowlist entries for promoted
> candidates. Still proposal-only: record/catalog/manifest v3
> fields (`license_status`/`page_type` on records, `signal_evidence{}`
> and `page_snippet_budget{}` in manifests, Worker `.sbin` derived
> artifacts). V2 remains authoritative for all published data.

Layer separation (DESIGN §11.2.5): v3 records stay **discovery/
ranking records only** — URL, title, headings, snippet ≤240, metadata.
Full text obtained by the MCP `read` tool's live fetch is never a
record field (the forbidden-field list below still applies in v3)
and is never cached in this repo; snippet budgets exist to support
ranking, not content reproduction.

### Candidate pool (`_state/candidates.json`)

Implemented in S1 with operational `schema_version: 1` (not 3 — the
file is internal state, not published schema; bumps are independent,
like `_state/hosts.json`). The binding field reference is the "S1
auto-discovery state" section below; the illustrative shape here
predates S1 and differs in field names (`seed_urls` ->
`seed_observations`/`inlinks`, `trial.pages_cap` -> `pages_cap`, …).
Operational state for auto-discovery (like `_state/hosts.json`, not
part of `catalog.json`, not distributed via Pages/mirrors). Metadata
only — no page bodies, snippets, or HTML. Illustrative shape:

```json
{
  "schema_version": 3,
  "updated_at": "2026-12-31T00:00:00Z",
  "candidates": [
    {
      "candidate_id": "example.org",
      "host": "example.org",
      "seed_urls": ["https://example.org/docs/"],
      "provenance": ["sitemap"],
      "status": "trial",
      "score": null,
      "first_seen_at": "…",
      "last_checked_at": "…",
      "signals": {
        "robots": {"verdict": "allowed", "fetched_at": "…", "http_status": 200, "sha256": "…"},
        "meta_robots": ["max-snippet:120"],
        "x_robots_tag": [],
        "max_snippet": {"declared": 120, "effective_cap": 120},
        "tdm_signals": [],
        "login_wall_detected": false,
        "paywall_detected": false,
        "license_links": []
      },
      "license_status": "unknown",
      "license": {"id": "unknown", "url": null, "attribution": "example.org"},
      "trial": {
        "pages_cap": 20,
        "pages_fetched": 20,
        "extractable_pages": 19,
        "sections": 0,
        "started_at": "…",
        "expires_at": "…",
        "decided_at": null,
        "decision": null
      },
      "quarantine": null,
      "transitions": [{"from": "candidate", "to": "trial", "at": "…", "reason": "…"}]
    }
  ]
}
```

- `status` (candidate pool): `candidate` → `trial` → `active`, with
  `quarantined` (blocked signal / low quality / budget or rate
  problems — **not** mere `license_status=unknown` under opt-out
  policy C) and `demoted` (was active, since withdrawn) as side
  states. `trial` candidates are **never** in `catalog.json` and are
  never searchable/published; trial section records are not committed
  as shards on `main` (DESIGN §11.2.2).
- `provenance[]`: `outbound_link` | `sitemap` | `llms_txt` |
  `frontier_list` | `query_miss` | `free_search_signal` |
  `manual_seed` (existing S0 allowlist sources / corrections).
- `signals{}`: the audit evidence of DESIGN §11.1.2 — robots
  verdict/`fetched_at`/`http_status`/body sha256 (never the raw
  robots.txt body), meta-robots strings, `X-Robots-Tag` values,
  `max-snippet` declared vs effective cap, any detected TDM/AI
  opt-out signals (`name`/`value`, best-effort, no overclaiming),
  login-wall/paywall flags, license links, plus (per checked URL)
  `canonical_url`/`final_url`. Proposed manifest counterpart:
  a per-version `signal_evidence` summary (counts + bounded examples,
  mirroring the `*_items` caps), not per-record evidence.
- `license_status`: `declared` | `unknown`. Declared = a license
  link / CC / SPDX id / known government-standard terms / terms page
  was detected and recorded with URL + attribution. Unknown still
  requires attribution (source host fallback, never empty) and the
  source URL, which every record already carries.
- `trial{}`: pages cap/fetched, extractable pages, section counts,
  quality indicators, mosaic-budget impact (below), decision and
  `decided_at`. Promotion requires signals-allow + quality +
  quota/budget (DESIGN §11.2.3); every transition appends to
  `transitions[]` with a non-sensitive reason.

### Record / catalog / manifest changes (proposed)

- **Record**: add `license_status` (inside the `license` object or
  top-level — implementation choice); `license.id = "unknown"` with
  `license.url = null` (proposed) represents unknown. All other v2
  fields, the ≤240-char snippet invariant, forbidden fields, ≤4 KiB
  record size, id derivation, and ordering are unchanged. Signal
  evidence is **not** duplicated per record (manifest/candidate-card
  level only, to bound record size). **S1 interim representation
  (no record change):** a promoted unknown-license source is a
  plain v2 allowlist entry with `license.id = "unknown"`,
  `license.url` = its first seed URL (attribution fallback URL,
  never null, so v2 record validation is unchanged), and
  `license.attribution` = the card attribution (host fallback).
  The card keeps `license_status` + detected license links.
- **Catalog**: `sources[].status` keeps `active`/`paused` for
  published sources; `trial` never appears in the catalog. A demoted
  source leaves the catalog (its candidate card records `demoted`).
  `license` gains the same `license_status` treatment as records.
- **Manifest**: proposed `signal_evidence{}` summary (above) and
  `page_snippet_budget{}` accounting (below), plus candidate
  provenance counts under `crawl.discovery`.
- **Allowlist/profile**: auto-generated source entries carry the same
  fields as today's manual entries (host/prefixes/seeds/license/
  profile); generation is machine-checked by the same `validate`
  gates, with no per-source human PR under policy C. The allowlist
  file's own `schema_version` bump (2 → 3) is part of the future
  implementation, not of this docs revision.

### Mosaic budget (proposed profile params + validation; S1: trial-only)

S1 status: the budget (2400 chars / 24 sections per page) is
enforced **in trial evaluation only** — `compute_trial_quality`
counts sections that would be dropped per trial page and a drop
ratio above the promotion threshold quarantines the candidate.
It is deliberately **not** applied to the published crawl yet:
adding it to the effective profile would change every
`profile_id`, and applying it to existing sources needs the
ranking-impact measurement described below. Manifest
`page_snippet_budget{}` accounting and the
`page_snippet_budget_exceeded` skip reason remain proposed.

Per-page aggregation guard (DESIGN §3.6): even at ≤240 chars/section,
many sections of one page can approximate its full text.

- Proposed extraction params, global defaults with only-tighten
  semantics like `snippet_max_chars`: `page_snippet_budget_chars`
  (proposed default and hard max **2400** chars/page) and
  `max_sections_per_page` (proposed default and hard max **24**).
  Effective per-section cap =
  `min(240, profile snippet_max_chars, max-snippet directive, page budget remaining)`.
- Enforcement (proposed, deterministic): per canonical page in
  document order; truncate the section that exhausts the budget to
  the remaining chars (drop it if <80 chars would remain — proposed
  floor), skip the rest as `page_snippet_budget_exceeded` (new
  proposed skip reason; counted, never silent).
- Manifest accounting (proposed): `page_snippet_budget{budget_chars,
  max_sections_per_page, pages_at_budget, sections_skipped,
  max_observed_total_snippet_chars}` per version; `validate` would
  group records by `(source, version, canonical_url)` and fail if
  summed `snippet_chars` or section count exceeds the profile caps.
- **Current data does not meet these proposed defaults**: the S0
  snapshot contains many pages above 24 sections / 2400 total snippet
  chars (measured 2026-12-31 on the then-current snapshot: 794 pages,
  median 7 sections but p90 25, max 329; median total snippet chars
  860 but p90 3515, max 52267). Applying
  the caps to existing sources therefore requires measuring ranking
  impact (37-query eval) at implementation time; the numbers above
  are starting proposals, not a claim about the current snapshot.

### Scoring features (proposed — keyword relevance primary)

Ranking is the main risk in replacing search-mcp (DESIGN §11.3.5).
The proposal needs almost no new stored fields — most features are
derived deterministically at search/index-build time from fields
that already exist (title, heading, heading_path, snippet ≤240, URL
path tokens, `lang`, `lastmod`/`fetched_at`, canonical, `license`):

- **Stored additions (proposed, minimal)**: record-level
  `page_type` (heuristic `guide`/`reference`/`api`/`faq`/`tutorial`/
  `other`/`unknown`, nullable) and source-level catalog/candidate
  fields `trust_tier` (official/gov/edu/docs/other — a capped
  secondary boost only), discovery provenance (curated/manual vs
  auto-probed), and reliability counters (consecutive healthy
  crawls, failures). Anchor terms from inlinks, if ever adopted,
  would be short aggregated terms keyed by URL in operational
  state — evaluated before adoption, never body text.
- **Derived at search time (not stored)**: per-term IDF from the
  index snapshot, fielded BM25F-style term frequencies with
  saturation and length normalisation (field order
  title > heading > heading_path > URL path > snippet; since there
  is no body, heading match is the primary signal), query coverage
  (all terms vs partial — a separate component so a
  partial-but-concentrated page cannot outrank full coverage via
  term frequency alone), proximity/phrase adjacency as its own
  component, exact/whole-word vs substring match quality, an
  early-position boost, language match, page-type/intent match,
  domain/page diversity caps, near-duplicate demotion (canonical /
  `page_hash` / title+snippet similarity), and official/declared
  and freshness as small secondary/tie-breaker components only —
  never a substitute for keyword relevance.
- **Tokenization (reader-side, proposed)**: NFKC + case-fold query
  and field tokens; Latin word tokens (FTS5 `unicode61`, porter
  optional) plus trigram substring recall for partial/code tokens;
  CJK via trigram recall + bigram rerank terms and optionally
  `Intl.Segmenter` word granularity in the JS reader; 1–2-char
  queries keep the LIKE substring fallback. Japanese variants
  (abbreviations, formal names, JP/EN names) are handled by an
  explicit planner synonym/variant expansion, evaluated like any
  other weight — tokenization impact is measured, not assumed.
- **Visible breakdown (proposed)**: the score is decomposed as
  BM25(fielded/snippet) + title/heading boost + coverage +
  proximity + official/declared boost + freshness tie-breaker,
  with per-term matched/missing fields. The evaluation harness /
  CLI debug view (e.g. a future `--explain`) returns and logs this
  breakdown; MCP responses keep a plain `score` by default
  (breakdown only on explicit debug request, to respect the
  response-size budget). Weights are tuned on the development
  portion of the fixed broad benchmark and verified on a held-out
  portion (DESIGN §11.3.5); the current `search_eval.py` recall@k
  smoke metric measures candidate inclusion only, **not** rank
  position — position-sensitive metrics (top-1/top-5, MRR,
  nDCG@10) are required for the ranking evaluation.
- **Snippet-only limitation (acknowledged)**: keywords occurring
  only in page body beyond the stored snippet/headings cannot
  match. Evaluation must classify misses as not-indexed /
  indexed-but-outside-snippet / indexed-but-misranked; only the
  last is fixable by scoring. No scoring field ever stores full
  text (forbidden-field list unchanged).

### Free Worker deployment (proposed — derived artifacts, not records)

The remote MCP/HTTP reader must fit the Cloudflare Workers **Free**
plan (DESIGN §11.3.6): heavy work at build time (GitHub Actions /
stdlib crawler precomputes tokenization, IDF, field features, and
compact `.sbin` postings/shards), light deterministic work at
query time in the Worker. **Cloudflare dependence is Workers
only** — R2, D1, Workers KV, and Durable Objects are out of scope
and must not be assumed (the D1-FTS5 comparison is removed from
the plan). GitHub-side infra (Actions compute/time, trial counts,
repo/Pages/Releases/artifacts storage and distribution, index
size) is assumed effectively unlimited for design purposes —
those are monitoring signals at most, never design constraints;
the **only** hard performance/scale constraint is the Free
Worker itself, so maximal precomputation is pushed to GitHub
Actions (multiple tokenization variants, field features/IDF/
postings, index variants, eval loops, shard layouts). As checked against the official docs on 2026-12-31,
Free limits include 100,000 requests/day, 10 ms CPU per invocation,
128 MB memory per isolate, a 64 MiB uncompressed Worker bundle,
Workers Static Assets (20,000 files/version, 25 MiB/file),
50 subrequests/request — re-verify at implementation time, as
these values change. Runtime fetching of shards from GitHub
Pages/raw is **not assumed** (excluded; only a future explicit
user-approved decision, DESIGN §11.6 R14). The Worker reader is
the **primary P0 deliverable/gate**; a local Node `node:sqlite`
FTS5 reader is evaluation/reference only, never the P0 gate. A plain
Worker isolate has no working local SQLite/FTS5 (`node:sqlite` is
a non-functional stub in the checked docs), and with the
Workers-only constraint D1/Durable Objects SQLite are not
evaluated. Existing implementations (WASM SQLite, OSS search
libraries, standard formats) are optional references only and
are never a condition of adoption.

Schema consequence (proposed): build-generated `.sbin`
postings/shard artifacts are **derived files, not index records**.
They would be produced deterministically from the v2/v3 records at
build time, referenced by sha256/size in a manifest-level
derived-files list, and delivered **inside Workers only**: bundled
in the Worker bundle or shipped as Workers Static Assets (read
via the ASSETS binding) — always sha-verified before use (the
catalog→manifest→shard record chain and the ≤240-char snippet
invariant are unchanged). Proposed derived-manifest entries:
`shards[]` (`id`, scope: source/category, term range or hash
bucket, `bytes`, `sha256`, asset path, record/page counts, hot/
cold flag, `format` id) plus a small global **router/registry**
artifact (sources/categories/domains/languages/trust +
term→shard routing ranges/buckets + per-shard bloom filters).
**A custom purpose-built format is the default**: this project's
unique path (snippet-only index + unlimited GA-side precompute +
Free Worker 10 ms queries) calls for a custom `.sbin`-style
compact binary tailored to it, specified briefly and generated
deterministically, with zero/low runtime dependencies (public
ideas/math such as BM25, front-coding, and varint may be reused
without adopting their code). Comparing against existing options
(JSON chunks, MiniSearch/FlexSearch-style libraries,
FlatBuffers/Arrow/CBOR, WASM SQLite) is an optional sanity
reference only — never a P0 gate and never a requirement to
adopt an existing library/format. The derived manifest still
carries a `format` id so generated variants remain identifiable. Each shard targets 1–2 MiB (split by term blocks when
larger; proposed split trigger to ratify, R14) and must support
partial reads (dictionary/block offsets or chunk-level selection)
— never whole-index parse/decompression at query time. The
current index (~2.3 MB gz / ~12.5 MB uncompressed JSONL, 10,392
records, measured 2026-12-31) fits the bundle/static-asset limits
easily in total, but queries must never assume the whole index is
loaded: the Worker selects ≤3 chunks (~2 MB, single-digit
subrequests — proposed caps, R14), fetches only those from its
own bundle/Assets, reranks ≤50 candidates, and otherwise returns
a coverage signal for fallback (search-mcp during transition,
query-driven discovery, or the local reader). Auto-discovery
growth is unbounded by design — monitored via growth KPIs with
automatic scale-out near Workers physical limits (next
subsection), never size-capped; a larger index is
handled by shard splitting and multiple Workers, with the local
full reader as fallback only if Worker budgets still fail —
never by paid plans or other Cloudflare products. A future
implementation must pass a benchmark in both workerd locally
(with real bundle/asset loading) and on a real Free Worker
deployment (warm/cold p50/p95/p99, CPU ms, memory, startup time,
asset bytes read, subrequests, candidate/chunk counts) against
pre-set pass/fail budgets before the Worker reader is adopted;
local Node `node:sqlite` FTS5 performance is not evidence for
Worker performance (DESIGN §11.3.6, open decisions R13).

### Growth monitoring + automatic scale-out + quality pruning (proposed)

Growth is the purpose of auto-discovery, and it is **unbounded by
design**: there are no total/per-host/per-source/per-category
size caps and no size-based promotion stops or gates anywhere in
this design. Track growth KPIs first (total pages/sections,
coverage, zero-rate improvement on broad queries,
freshness/quality — DESIGN §11.2.4) and record scale metrics
(total pages/sections, deployed shard bytes, shard/file counts,
per-host/per-source/per-category shares) in a manifest `growth{}`
monitoring block for observability only — never as stop/threshold
gates. Scale illustrations from current ratios (~800 pages /
~10k sections today; ~20k/200k/~250 MiB, ~100k/1M/~1 GiB, and
~1M/10M/~10 GiB as the index grows; refined by benchmark) are
planning references for shard/Worker placement, not limits.
Automatic scale-out triggers only on proximity to **Workers
physical limits** (files per Worker version, per-file size,
practical per-Worker asset volume, Worker count, CPU benchmark
budgets): the normal build/deploy pipeline then re-shards,
adds asset files, and splits across more Workers/routes —
promotions are not size-gated while this runs. No repo/index
size cap is a design constraint: GitHub-side storage, compute,
and trial volume are assumed effectively unlimited (monitor
only); shards are CI-generated derived artifacts deployed into
Worker assets (whether shard files are also kept in git, Pages,
Releases, artifacts, or multiple repos/branches is an operational
choice at build/deploy time — runtime serving stays Workers-only,
and public GitHub fetch by the Worker remains not assumed).
Pruning/demotion is **quality/rights/freshness only**
(robots/noindex/takedown signals, repeated failures,
near-duplicate >0.80 similarity, chrome pollution, staleness) —
never removal because something is large, and healthy high-value
actives are not removed for size. Candidate expiry is operational
cleanup of unpromoted candidates, not a growth cap:
`trial_expires_days` 14, `quarantine_max_days` 30 (recorded as
`trial.expires_at` / `quarantine.until`, stale threshold 180
days, DESIGN §11.2.3; expired candidates may be re-probed).
Validation (proposed): build reports the `growth{}` monitoring
block; no size-based promotion stop exists to validate.
**Pre-S1 check:** scale-out + quality pruning implemented and
tested with simulated 10x/100x growth verifying that expansion
happens automatically and no size-based promotion stop occurs
before auto-promotion is enabled continuously — growth itself is
never gated on size.
Nothing here is implemented in v2 today (only per-source
`max_pages`-style profile budgets exist). S1 adds no size caps
either: growth monitoring remains a reporting concern for the
Worker scale-out work, and trial/quarantine expiry (implemented,
see the S1 section) is operational cleanup only.

### Migration v2 → v3 (proposed plan)

1. Stamp-only migration like v1 → v2: derive `license_status` from
   the existing `license` object (all five current sources are
   `declared`), stamp proposed `page_type` as `unknown` until the
   crawler heuristic computes it on a later crawl (never guessed
   retroactively); backfill the candidate pool with the current
   allowlist sources as `active` / `manual_seed`, with signal
   evidence fields `null` + "not recorded until next crawl" —
   evidence is never fabricated retroactively.
2. Record `id`s, URLs, hashes, and counts are unchanged by the
   migration itself (license/signal fields are not id inputs).
   Snippet changes from `max-snippet`/mosaic enforcement happen at
   crawl time, not in the stamp.
3. Bump `schema_version`/`index_schema` 2 → 3 in catalog/manifest/
   records (and the allowlist file); readers must explicitly handle
   v3 rather than guessing, mirroring the v1 → v2 rule. Replace the
   `schema/*.json` files and extend `validate` (+ golden/negative
   tests) in the same implementation change.
4. Until that change lands, v2 remains fully valid: this section
   changes no files and no validation behaviour.

**S1 interim migration (implemented, non-destructive):** no
v2 -> v3 record bump happened. Existing records, catalog,
manifests and `profile_id`s are byte-unchanged; the only new
data file is `_state/candidates.json`, backfilled by
`prospect.py discover` with the five current allowlist sources
as `active`/`manual_seed` cards (signal evidence fields start
at their `unknown`/null defaults — nothing is fabricated
retroactively). A future v3 record migration remains stamp-only
as planned above: `license_status`/`page_type` are not id
inputs, so ids/URLs/hashes/counts stay unchanged, and any
snippet changes from max-snippet/mosaic enforcement happen at
crawl time. Readers must still reject `schema_version != 2`
for published data until a real v3 lands.

## Record (`docs.jsonl.gz`, one JSON object per line, `id` ascending)

Key order is fixed (see `RECORD_FIELDS` in `scripts/crawler.py`):

| field | notes |
|---|---|
| `id` | first 16 hex of `sha256(source_id \0 canonical_url \0 heading_path\0joined [\0#n])`; `n` = occurrence ≥2 of a duplicate heading path on the same page |
| `url` | display URL of the section: normalized final URL, plus `#anchor` when the heading has one |
| `canonical_url` | dedup/ID basis: in-allowlist canonical if present, else final URL; normalized with `www.` stripped (DESIGN §3.10.4) |
| `title` | page title ≤300 chars (fallback: last path segment, else host) |
| `heading` | section heading ≤120 chars; lead/no-heading sections use the title |
| `heading_path` | ancestor headings, last 8 kept, each ≤120 chars; `[title]` for lead/no-heading |
| `snippet` | ≤240 chars, query-independent; first emitted section prefers meta description (`meta_description`), otherwise `first_paragraph` / `lead` |
| `lang` | `<html lang>` primary value, else detected (`ja`/`en`/`""`) |
| `source`, `version` | source id and version (`current` in PoC) |
| `fetched_at` | ISO-8601 UTC of the page fetch; preserved for unchanged records |
| `content_type`, `status` | response content type (no parameters) and HTTP status |
| `license` | `{id, url, attribution}` — must equal the allowlist entry |
| `robots_allowed` / `noindex` / `noarchive` | always `true` / `false` / `false` in stored records |
| `hash` | sha256 of normalized `heading + section prose` |
| `page_hash` | sha256 of normalized whole-page prose (headings + prose) |
| `lastmod` | Last-Modified header as ISO-8601 UTC, or `null` |
| `snippet_chars` | `len(snippet)` |
| `snippet_strategy` | `meta_description` / `first_paragraph` / `lead` (per the source profile's strategy order) |
| `profile_id` | first 32 hex of sha256 of the canonical JSON of the source's *effective profile* (see Profiles below); identical for every record of a source under one config |
| `schema_version` | `2` |

Forbidden fields: `text`, `body`, `content`, `html`, `raw`, `markdown`,
`full_text`, `paragraphs` (and any field outside the table). Record JSON
≤4096 bytes. Serialization: compact separators, `ensure_ascii=False`,
`id` ascending; gzip `mtime=0`, level 9 → byte-stable rebuilds.

PII: email addresses and obfuscated contact patterns are redacted
(`[redacted]`) from `title`, `heading`, `heading_path`, and `snippet`
before storage (extraction, record building, and the `build`
cleaning pass). Covered forms: plain/`mailto:` addresses; spaced or
unspaced bracket/paren `[at]`/`(at)` + `[dot]`/`(dot)` forms
(`name [at] host [dot] tld`, `name(at)host(dot)tld`, mixed
bracket/literal forms such as `name [at] host.tld`); and the
bare-word form `name at host dot tld` (incl. hyphen-spaced
variants), which counts only when email-like — known/common TLD,
no prose stopword local/host label — so ordinary English such as
"look at the dot product of vectors" and "the resource at
example.com/contact" is preserved (bare-at + literal-domain is
intentionally not matched for the same reason; bracket-at +
literal still is). `validate` treats any remaining pattern in
those fields as an **error** (zero warnings tolerated).

## URL normalization (DESIGN §3.10)

`scheme`/`host` lowercased, IDNA, trailing host dot removed, one leading
`www.` stripped for dedup/ID keys (`url` keeps the fetched host), default
ports removed, userinfo removed, path dot-segments resolved, duplicate
slashes collapsed, trailing slash stripped (root excepted), percent-encoding
normalized (unreserved decoded, hex uppercased, `%2F` preserved), fragment
dropped for page identity (kept only as a section anchor in `url`), tracking
query params (`utm_*`, `fbclid`, `gclid`, `mc_cid`, `mc_eid`, `_ga`, `ref`,
`msclkid`, `igshid`) removed and the rest sorted. Idempotent; golden-tested.

## Profiles (`config/allowlist.json`, schema v2)

The allowlist carries **global defaults** (`defaults`, profile-shaped)
plus per-source `profile` overrides. The *effective profile* of a
source is defaults ← legacy source budget fields (`max_pages`,
`max_response_bytes`, `rate_limit{...}`) ← `profile`, normalised to:

- `discovery`: `seeds` (subset of the source seeds), `sitemap`
  (`auto` = robots entries + configured URLs (+ `/sitemap.xml`
  probe when neither exists) | `urls` = configured only | `off`),
  `sitemap_urls`, `llms_txt` (`off`|`links`), `llms_txt_urls`,
  `follow_links`, `max_depth`, `sitemap_max_bytes`,
  `sitemap_max_urls`, `sitemap_max_children`, `llms_max_bytes`,
  `llms_max_links`.
- `scope`: `hosts` + `path_prefixes` (from the source entry, not
  overridable), `include_path_prefixes` (may only narrow the
  source prefixes), `exclude_path_patterns` (fnmatch on
  path[/query]; counted as `profile_excluded`), `strip_www`,
  `trailing_slash` (source settings, echoed).
- `budget`: `max_pages`, `max_attempts` (effective value is also
  bounded by 4×`max_pages`), `max_response_bytes`,
  `timeout_seconds`, `max_redirects`, `delay_seconds`,
  `requests_per_second` (effective rps ≤ 1/delay).
- `extraction`: `content_selectors` / `exclude_selectors` (simple
  selectors only: `tag`, `.class`, `#id`, `tag.class`, `tag#id`),
  `exclude_roles`, `exclude_class_tokens`, `table_mode`
  (`text`|`skip` tables), `snippet_strategy_order`,
  `snippet_max_chars` (≤240 hard cap).
- `metadata`: `license`/`attribution`/`version`/`languages`
  (echoes of the source entry; a profile may repeat them only
  identically, and languages only as a subset).

Guardrails (enforced by `effective_profile()` and `validate`;
unknown keys are rejected at every level): profiles **cannot**
override robots/`noindex`/`noarchive`/`nosnippet` handling,
allowlist hosts or prefix widening, license, removals, or PII —
those keys do not exist in the profile schema. Numeric caps may
only tighten vs the global defaults *and* vs the source's legacy
caps (smaller pages/attempts/bytes/timeout/redirects/snippet,
larger delay, smaller rps, smaller discovery caps/depth);
sitemap/llms URLs must be on an allowlisted host, and an
`llms-full.txt` URL is refused (including percent-encoded
spellings such as `llms%2dfull.txt`). Configured
seeds/sitemap/llms URLs are **https-only** (all live sources are
https), in both the defaults and profile layers. URL lists carried
by the global `defaults` layer are validated with no source
context there, so they are re-validated against each source's own
allowlist hosts when its effective profile is resolved
(`effective_profile()`/`validate`/`crawl_source` all enforce this;
a defaults `sitemap_urls` entry on a foreign host is rejected).
Legacy budget fields that exceed
the global caps are clamped in the effective profile and flagged
by `validate`. `profile_id` = first 32 hex of
`sha256(canonical_json(effective_profile))` (sorted keys, compact
separators); it is stored in the manifest (`profile_id` +
full `profile`) and in every record, and `validate` recomputes it
from the current allowlist.

## Discovery + conditional GET (P1 crawl)

Candidate order per run: **seeds** (depth 0) → **sitemap**
candidates (depth 0, lastmod descending, unknown lastmod last,
URL tie-break) → **llms.txt** links (depth 0) → **link BFS**
(depth+1 per hop, ≤ `max_depth`, unless `follow_links` is off or
the page says `nofollow`). Every candidate is classified before
queueing (`allowlist_out` / `disallowed_path` / `profile_excluded`
are counted immediately, per-item audit lists stay bounded by the
existing 100-per-reason manifest cap) and every queued candidate
is accounted exactly once in the run (fetched / not_modified /
skipped / failed).

Sitemap handling (`scripts/discovery.py`, stdlib XML only):
robots.txt `Sitemap:` entries and/or profile `sitemap_urls`;
index files are followed one level (≤ `sitemap_max_children`
children — bounded by the same byte/entry caps); gzipped sitemaps
are decompressed with a hard output bound; DOCTYPE/ENTITY
declarations anywhere in the entire bounded (post-decompression)
buffer are rejected outright as a `parse_error` counted in
`sitemap_errors` (no external entities ever, and internal entities
cannot expand into `<loc>` values via comment padding);
transport reads are byte-bounded (`sitemap_max_bytes`); each hop
is allowlist-host + robots checked before fetching; entry counts
beyond `sitemap_max_urls` are counted in `discovery` as truncated
with the true total. llms.txt handling fetches only `llms.txt`
documents (≤ `llms_max_bytes`), extracts links only
(markdown/bare/href; relative links resolved), caps at
`llms_max_links`, and **never fetches `llms-full.txt`** (links to
it — including percent-encoded spellings, recognised after
percent-decoding the basename — are skipped and counted as
`llms_full_skipped` — its content is never fetched or stored). All discovery counters (fetches,
entries, in/out-of-scope, duplicates, truncations, per-reason
errors) land in the manifest version's `crawl.discovery` — a
failed/huge/disallowed sitemap degrades to seeds+BFS, visibly.

External outlinks (S1 prospecting evidence): during the BFS
link pass, every distinct `(origin_url, target_url)` pair whose
target classifies `allowlist_out` is collected (URLs only, never
followed) into the crawl result's `external_outlinks` and the
per-source crawl summary (`results/crawl-latest.json`, workflow
artifact `result.json`). `scripts/prospect.py discover`
aggregates these (plus manifest `allowlist_out` items and stored
conditional links) into candidate inlinks. In-scope handling,
accounting and the manifest itself are unchanged.

Conditional GET: for each queued page the crawler looks up
validators in `_state/conditional.json` (keyed by page key, with
fetched/final/canonical aliases; entries hold `etag`,
`last_modified`, `final_url`, `canonical_url`, stored outlinks
(URLs only, in-scope, ≤50/page) and `updated_at` — **never a body
or HTML**) and sends `If-None-Match`/`If-Modified-Since`. A `304`
is accounted as `not_modified` (no extraction; the page's records
are retained as `retained_not_modified_*` and any pending-gone
strike is cleared), and the stored outlinks re-seed the BFS
frontier. An `ETag` change (or absent validators — e.g. hosts
that send neither, such as Cloudflare's docs) simply refetches
normally. Validators persist only when the source's snapshot is
written (gate-pass) — fingerprint semantics — and are pruned at
build/crawl to pages still in the snapshot.

## Manifest (`sources/<id>/manifest.json`)

`schema_version` (2), `source_id`, `profile_id`, `profile` (the full
effective profile), `distribution` (`base_url` + `mirrors[]`, identical
to the catalog's), `updated_at`, `ua`, `robots_policy`
(`RFC9309`), `removals_applied`, and `versions[]` each with `version`,
`profile_id`, `snapshot_commit` (git HEAD at build time, may be `null`),
`built_at`, `index_schema` (2), `stats` (`docs`, `sections`, `uncompressed_bytes`,
`gzip_bytes`, `noheadings_fallback`), `files[]` (`path`, `sha256`, `bytes`,
`records`), `crawl` (`fetched_from`, `fetched_to`, `requests` incl. robots
and discovery fetches, `profile_id`, and `discovery{}` — sitemap/llms
fetches, entries, in-scope/truncated/error tallies, seeds, max_depth),
`diff` (`added`/`changed`/`removed`/`unchanged` by record id/core fields),
`counts` (`fetched`/`not_modified`/`skipped`/`failed` pages), reason
tallies `skipped[]` / `failed[]` (failed entries may carry
`stopped_host: true`), bounded audit lists `skipped_items` / `failed_items`
(≤100 per reason + `*_items_truncated` flags), and `retention`
(P0/P1 accounting, below).

Accounting invariant: `fetched + not_modified + skipped + failed` equals
the number of unique candidate URLs considered **in that run** (seeds +
sitemap/llms candidates + discovered links, external ones counted once
as `allowlist_out`). `max_pages` caps *fetched* pages; the profile
`max_attempts` cap (≤4×max_pages) bounds total fetches; everything
left in the queue is counted `max_pages_exceeded`.

**Retention + shrink gate (P0).** A page that was not successfully
fetched in a run never loses its published records merely for that
reason: prior records are retained verbatim for transient failures
(timeout, network, 5xx, 401/403/429, CAPTCHA, too many redirects,
extract/too-large/not-html, `robots_unavailable`,
`host_stopped`/`host_paused`/`host_cooldown`, `max_pages_exceeded`,
and pages simply unseen in a partial/`--limit-pages` crawl). Policy
outcomes delete prior records immediately (`robots_disallowed`,
`noindex`, `noarchive`, `nosnippet`, `removed_by_removals`).
`http_404`/`http_410` use a **two-strike** rule: on the first
encounter prior records are retained and a pending strike is
persisted (`_state/pending-gone.json`, below); only a second
consecutive encounter of the same page (fetched/final/canonical
identity keys all match, so canonical != fetched pages are covered)
deletes them as confirmed "gone". A successful fetch or a policy
outcome clears a strike; transient/unseen runs neither confirm nor
reset it. The manifest `retention` object — present on **every**
version (zero/default where no run accounting applies; `build`
fills and folds in its own removal/cleaning counters) — explains
the outcome per snapshot: `retained_transient_*`,
`retained_not_attempted_*`, `retained_not_modified_*` (conditional-GET
304 confirmations, P1), and `retained_pending_gone_*` (plus
`pending_gone_pages`, strikes outstanding after the run) vs
`removed_policy_*` and `removed_gone_*` (pages and sections), plus
`partial` and the cleaning counters (`pii_redacted_records`,
`chrome_dropped_records`, `meta_transferred_records`). Audit items
(`skipped_items`/`failed_items`) carry `final_url`/`canonical_url`
when known so retention matching does not depend on the fetched
URL alone. In addition the **shrink gate** fails the source
(exit 3, no shards/manifest written, host health and pending-gone
strikes still persisted) on: `fetched + not_modified = 0`, >30% record
or page drop vs the prior snapshot, fetched+not_modified below 20% of
prior docs (per-source minimum; skipped for explicit `--limit-pages`
partial crawls, which rely on retention), failure-rate >50% (≥5 attempts),
or >30% of prior sections removed by policy/confirmed-gone
outcomes (first-strike 404/410 pages are retained, so they do not
count). `--allow-shrink` is the operator override after review
(bypasses the gate entirely for that run).

Skip reasons: `robots_disallowed`, `robots_unavailable`, `noindex`,
`noarchive`, `nosnippet`, `allowlist_out`, `disallowed_path`, `host_stopped`,
`host_paused`, `host_cooldown`, `too_large`, `not_html`, `duplicate`,
`removed_by_removals`, `max_pages_exceeded`, `extract_error`,
`profile_excluded`, `max_depth_exceeded`, `discovery_cap_exceeded`
(reserved for bounded discovery excess; in practice excess sitemap
entries are represented by the `discovery` truncation counters plus
`max_pages_exceeded` for queued candidates).
Fail reasons: `http_401`, `http_403`, `http_404`, `http_410`, `http_429`,
`http_5xx`, `captcha_challenge`, `timeout`, `network_error`,
`too_many_redirects`, `extract_error`.

## Catalog (`catalog.json`)

Single entry point: `schema_version` (2), `updated_at` (max manifest
`updated_at`), `snippet_max_chars`, `distribution`
(`base_url` + ordered `mirrors[]`), `sources[]`
sorted by id with `id`, `name`, `hosts`, `languages`, `status`
(`active`/`paused`), `license`, `profile_id`, `manifest` (relative path),
`manifest_sha256` (sha256 of the manifest file bytes), `updated_at`,
`counts` (`docs`, `sections`, `skipped`, `failed`, `not_modified`),
`versions[]` (`version`, `sections`, `docs`, `docs_path` = first shard).

## Distribution + MCP reader contract (P1)

Primary distribution is **GitHub Pages**
(`https://toyfer.github.io/vertical-index/`, published by
`.github/workflows/pages.yml` from `catalog.json` + `sources/**` +
`schema/**`); the **raw GitHub** URLs
(`https://raw.githubusercontent.com/toyfer/vertical-index/main/...`)
are the fallback mirror. All in-repo paths stay relative;
`distribution.base_url`/`mirrors[]` (identical in catalog and every
manifest) is the only place the endpoints are named, so a future
Worker-based mirror (bundle/static assets, or a Worker fetching
this distribution) is a config/derived-artifact change, not a
record schema change. (Cloudflare dependence is Workers only —
R2/D1/KV/Durable Objects are not assumed; see the proposed
Free Worker subsection above.)

Builder-side resolution of `distribution` (in `resolve_distribution`):
`VERTICAL_INDEX_BASE_URL` env override → allowlist
`distribution.base_url` → built-in Pages primary; `mirrors` is then
[resolved base_url, configured mirrors…, Pages, raw] deduplicated.

Reader-side resolution (the thin MCP reader, a separate repo — not
implemented here): (1) if `VERTICAL_INDEX_BASE_URL` is set, bootstrap
`catalog.json` from `<env>catalog.json` and resolve every relative
path against the env value; (2) otherwise bootstrap from the
reader's built-in well-known URLs in order (Pages, then raw), then
resolve manifest/shard paths against the fetched catalog's
`distribution.base_url`, falling back through its `mirrors[]` on
fetch failure. The reader then: fetches `catalog.json` (verifying
nothing — it is the entry point), fetches each needed manifest and
**verifies `manifest_sha256`** from the catalog, fetches shards and
**verifies `files[].sha256`/`bytes`** from the manifest, builds a
local disposable FTS5-trigram index from the verified records
(never writes back), and serves `search` per the contract below.
`read` fetches the original page live at query time (with its own
robots/rate safety) and never consults a stored body — there is
none. This layer separation is permanent in the proposed direction
too (DESIGN §11.2.5): the index is the discovery/ranking layer
(snippet records only), `read` is the on-demand fetch/extract layer
at query time, fetched text is treated as untrusted quoted data, and
no full text is cached in this repository. The future
search-compatible `search`/`read` tool shapes and the split
search-vs-read evaluation metrics are proposed in DESIGN §11.3.3/
§11.3.4 — not implemented here. Cache reality: raw GitHub serves `text/plain` with ~300 s
caching, Pages ~10 min; sha verification makes stale-cache reads
safe (a mismatch fails closed to the next mirror/refresh).

## `_state/hosts.json`

Per normalized host: `fingerprints` (`robots_sha256`, `root_sha256`,
`etag`, `last_modified` — updated only on successful crawls), `robots`
(`fetched_at`, `http_status`, `sha256`, `policy`, `ttl_seconds` /
`ttl_hours` (≤24h: Cache-Control `max-age` if shorter, else 24h),
`expires_at`, and structured `rules` — the parsed allow/disallow/
crawl-delay groups, never the raw robots.txt body — used to reuse
the policy until expiry and re-fetch afterwards), `health`
(`last_checked_at`, `last_success_at`, `last_status`,
`consecutive_failures`, `cooldown_until` ≤7 days: bounded backoff
6h→24h→72h→168h raised to a server `Retry-After` when larger —
honoured on 429 **and** 5xx/robots responses, including a single
500 that does not stop the host, and not cleared by a success
update until it expires and a later run succeeds without one),
`paused`, `pause_reason`). `cooldown_until` is enforced at crawl
start (skipped as `host_cooldown`; `--force-unpause` overrides).
Health is updated on every run — including shrink-gate and other
crawl failures, and (via the workflow persist step) validation
failures; fingerprints only on success (DESIGN §5.5). Pause: 2
consecutive `robots_unavailable`, or ≥3 consecutive failures;
manual unpause via `--force-unpause` / workflow input.
Robots.txt transport: ≤500 KiB with the transport read itself
bounded to 500 KiB + 1 byte, manual redirects (≤5, loop-safe,
final host must match), fail-closed except explicit 404/410.
The same manual-redirect discipline applies to pages: every hop and
the final URL are scope/robots-checked before fetching or storing
(including the raw pre-normalization URL and its trailing-slash
variant, so `Disallow: /x/` blocks a slashless `/x` fetch that
normalization would otherwise store under the stripped form; the
RFC 9309 parser itself remains prefix-exact).
`X-Robots-Tag`/meta `none` expands to `noindex` + `noarchive`.
Since S1, `max-snippet:N` is enforced per page: the snippet cap
becomes `min(profile snippet_max_chars, N, 240)`, and
`max-snippet:0` is accounted as `nosnippet` (policy skip);
`max-snippet:-1` means no limit. Conflicting declarations
resolve to the strictest (minimum).

## `_state/pending-gone.json`

Two-strike 404/410 confirmation state: `schema_version`,
`updated_at`, and `sources.<source_id>.<pending_key>` entries with
`count` (strikes so far, 1 = retained pending confirmation),
`first_seen`, `last_seen`, `status` (404/410), and `keys` (all
identity page-keys observed for the page: fetched, final, and
canonical URLs). Written on every `crawl` run — including
shrink-gate failures, like host health — pruned by `build` for
pages removed from the snapshot, and validated when present.
Pages never previously published are not tracked (nothing to
retain or delete).

## `_state/conditional.json`

Per-page conditional-GET state (P1): `schema_version` (1),
`updated_at`, and `sources.<source_id>.<page_key>` entries with
`etag` and/or `last_modified` (response validators as observed),
`final_url`, `canonical_url`, `links` (the page's in-scope
outlinks, absolute display URLs, ≤50 — used to re-seed BFS after a
304, since a 304 carries no links), and `updated_at`. Fetched,
final and canonical URL keys alias to the same entry. **No body,
HTML or full text is ever stored here** (validate rejects unknown
fields and validator-less entries). Written by `crawl` only for
sources whose snapshot passed the shrink gate; pruned by
`build`/`crawl` to pages still in the snapshot. Sites that send no
validators simply have no entries (conditional GET is then a
no-op for their pages).

## S1 auto-discovery state (`_state/candidates.json`, `config/frontiers.json`)

Implemented by `scripts/prospect.py` (stdlib only; commands
`discover` / `trial` / `promote` / `expire` / `demote` /
`validate`). Operational state, not published schema: this file
is not in `catalog.json`, not distributed via Pages/mirrors, and
`schema_version: 1` is independent of the published v2. `validate`
checks its shape when present (status/license enums, no duplicate
hosts, attribution never empty, parseable timestamps, and a
recursive scan rejecting the record forbidden fields plus
`snippet` anywhere in the file).

**Frontier config** (`config/frontiers.json`, `schema_version: 1`):
`categories[] {id, name, entries[] {name, url, path_prefixes?,
languages?, license_hint?{id,url,attribution}}}` plus `settings`
(trial caps/days/delay, mosaic budget, promotion thresholds;
defaults in `prospect.DEFAULT_SETTINGS`). Entries must be https
URLs on public hosts (loopback/private/reserved rejected);
`llms-full.txt` entries are rejected. Loading a missing file
yields no entries and the default settings.

**Candidate card** (one per normalized host, `candidate_id ==
host`, www-insensitive; list sorted by `candidate_id`, JSON keys
sorted, 2-space — deterministic for a fixed `--now` and inputs):

- `host`, `name`, `languages[]`, `path_prefixes[]` (config/manual
  prefixes unioned with prefixes inferred from curated seed URLs
  only — the seed's directory path, a file-like seed contributing
  its parent directory; preserved across repeated refreshes).
  Discovered/sitemap example URLs are **not** used for inference:
  in the first live cycle (2027-01-01) their alphabetically-first
  examples (`/`, `/about/...`, `/blog/...`) widened promoted scope
  to the whole host, and a transient-prefix bug dropped
  config-only prefixes (`/ref/`, sqlite's `/`).
- `status`: `candidate` | `trial` | `active` | `quarantined` |
  `rejected` | `demoted`. `rejected` is the permanent removals
  guard; `demoted` applies only to auto-promoted sources.
- `provenance[]`: subset of `manual_seed` | `frontier_list` |
  `outbound_link` | `sitemap` | `llms_txt` | `query_miss` |
  `seed_list` | `auto_candidate`.
  (`free_search_signal` from DESIGN §11.2.1 is not implemented.)
- `auto_discovery{}` or `null`: for outbound-only cards, the
  automatically inferred seed (`seed_url`, a real observed target
  upgraded to https when only http was observed),
  `inferred_prefixes[]` (link-cluster scope: a specific prefix
  only when >= half the distinct targets sit under it with
  support >= 2, else `/`), `targets_considered`, `prefix_support`,
  `distinct_origin_pages`, `distinct_sources`, `https_targets`,
  `materialized_at`. Priority ordering components themselves
  (frequent/multiple inlinks, docs-like host/path bonuses,
  platform deprioritisation, age) are recomputed deterministically
  in `prospect.py` (`_priority_components`) -- they order the
  trial queue, they never exclude a host.
- `seed_observations[]`: deduplicated `{url, kind, category,
  source_id, name}` for `manual_seed` + `frontier_list` seeds.
- `inlinks[]`: deduplicated `{origin_url, target_url, source_id}`
  outbound observations (origin is the indexed page URL when
  known, else `null` for manifest audit items). Full list, not
  examples — counts derive from it.
- `discovered_urls[]`: at most 20 example URLs (outbound targets
  + sitemap/llms examples), sorted. Examples only; totals live
  in `counts`/`discovery_evidence`.
- `discovery_evidence{}`: per-kind snapshots
  (`sitemap {fetches, entry_count, in_scope_count, errors,
  example_urls}`, `llms_txt {..., llms_full_skipped}`,
  `query_miss {in_scope_count}`), replaced on each fetch.
- `frontiers[]`: category ids that listed this host.
- `counts {observations, by_kind{}}`: derived from the lists
  above (frontier/manual seed counts, inlink count, in-scope
  discovery counts). Re-running `discover` on the same evidence
  is idempotent.
- `signals {robots {verdict allowed|unavailable|unknown,
  fetched_at, http_status, sha256}, meta_robots[], x_robots_tag[],
  max_snippet {declared, effective_cap}, tdm_signals[{name,value}],
  login_wall_detected, paywall_detected, license_links[],
  hard_blocks[], canonical_url?, final_url?}`: audit evidence
  only (robots body never stored; meta/header values truncated).
  `hard_blocks` codes: `robots_unavailable`, `robots_disallowed`,
  `noindex`, `noarchive`, `nosnippet`, `http_401/403/429`,
  `captcha_challenge`, `tdm_optout`, `login_wall`, `paywall`,
  redirect/network codes from the probe.
- `license_status`: `declared` | `unknown`; `license {id, url,
  attribution}` (unknown: `id="unknown"`, `url=null` **on the
  card only**, attribution = host fallback, never empty).
  Declared sources are rel=license links found by the probe,
  CCP/SPDX-style id detection, or a curated frontier
  `license_hint`. Declared is a preference, never a gate.
- `trial {started_at, expires_at (start+14d), pages_cap,
  pages_fetched, extractable_pages, sections, skipped{},
  failed{}, quality{...}, score, decision
  (qualify|quarantine|expired|rejected|null), decided_at,
  reason_codes[]}` or `null`. `quality` is numeric only:
  `extractable_ratio`, `snippet_ratio`, `heading_ratio`,
  `near_duplicate_pages/ratio` (exact `page_hash` or SimHash
  Hamming <=3 vs the published index), `mosaic_dropped_sections/
  overrun_pages/drop_ratio` (2400 chars / 24 sections per page),
  `languages[]`, `score` (weighted sum, see `prospect.py`).
  Trial records themselves are never persisted.
- `quarantine {reason, since, until (since+30d)}` or `null`;
  `promotion {auto: true, promoted_at, provenance}` or `null`;
  `source_id` (active source id), `demoted_source_id?`;
  `score` (prospect heuristic before trial, trial score after,
  1.0 when active); `reason_codes[]` (current status reasons);
  `first_seen_at`, `last_seen_at`, `last_checked_at`;
  `transitions[{from, to, at, reason}]` (append-only audit).

**Prospecting sources** (`discover`, offline by default):
manual backfill from the allowlist; frontier entries; outbound
evidence already persisted by crawls — per-run
`external_outlinks` (`{origin_url, target_url}` collected by
`crawl_source` for allowlist-out links, carried in
`results/crawl-latest.json` and workflow artifact `result.json`),
manifest `allowlist_out` audit items, and stored conditional-GET
links; plus an optional query-misses file whose **query text is
never read** (only explicit URL fields) and an optional operator
seed list (`--seed-list`: text, one URL/domain per line with `#`
comments, or JSON `urls`/`seeds`; normalised to https). Every
discovered public host is persisted as a candidate card (no
category exclusion; only non-public hosts, non-http(s) targets
and `removals.json` matches are refused/rejected), and
outbound-only cards are materialised with `auto_candidate` seed
observations inferred from their inbound-link clusters
(self-links where origin host == target host are not candidate
evidence and are skipped). With `--fetch-signals`
(and optionally `--fetch-discovery-docs`) each targeted
candidate additionally gets a robots fetch (fail-closed), one
robots-checked seed probe (meta/X-Robots-Tag/max-snippet/TDM
headers/login-paywall markers/license links), and same-host
sitemap (robots entries or `/sitemap.xml`, one index level,
bounded) / `llms.txt` link evidence. No fetch ever follows a
candidate link outside its own host during prospecting, and
private/loopback hosts are refused as observation targets.

**Trial queue / batch** (`select_trial_batch`, used by
`trial --all-eligible [--batch N] [--max-seconds S]`): the
persisted candidate pool is an unbounded queue. Eligibility is
status/retry/cooldown only (active/rejected/demoted never;
quarantined until expiry, then retry; qualifying unexpired
trials await promotion; expired trials re-trial; paused/
in-cooldown hosts from `_state/hosts.json` honoured, never
forced; unseeded outbound-only cards reported `no_seed`).
Eligible hosts are ordered by `_prospect_score` priority plus a
capped age bonus (score is ordering-only: curated seeds,
repeated independent inlinks, https targets, docs-like bonuses;
platform-style hosts deprioritised by 0.25 but never excluded),
then host name. `--batch` (default
`settings.trial_batch_size`, 5) caps how many are trialled in
this run -- the remainder are reported `deferred` and stay
queued; this operational per-run bound is **not** a corpus,
candidate-count or promotion cap at any level.

**Trial** (`trial --host H|--all-eligible [--max-pages N]`,
N in 1..30, default settings 20): seeds the normal
`crawl_source` with a synthetic single-host config
(host-wide trial scope `["/"]`, sitemap/llms off, BFS depth 2)
behind a shared >=1 req/s/host rate limiter, removals applied,
robots fail-closed (probe result is handed over as the cached
robots entry), `max-snippet` enforced per page, CAPTCHA/401/
403/429 stopping the host. Records exist only in memory; the
card keeps aggregates. A qualifying trial leaves the card in
`trial` with `decision="qualify"` pending promotion; hard
blocks and quality failures move it to `quarantined` (30 d);
a removals match moves it to `rejected`. Trial expiry (14 d)
returns the card to `candidate` via `expire` (re-probeable).

**Promotion gate** (`promote`, dry-run unless `--apply`):
qualify = status `trial` + `decision="qualify"` + trial not
expired + robots verdict `allowed` + no `hard_blocks` + no
removals match + host/source-id not already active + all
`settings.promotion` quality thresholds re-checked + non-empty
attribution. **No size/count cap of any kind is consulted.**
On apply, a plain v2 allowlist entry is generated (slug
source id from the host, card prefixes/seeds capped to 10
seed *examples* — BFS/sitemap still expand coverage — legacy
budget fields mirroring the manual sources, profile
`llms_txt=links/max_depth=3/sitemap=auto`, unknown license as
described under the v3 proposal above), `config/allowlist.json`
is rewritten (existing entries byte-content unchanged),
`sources/<id>/source.json` is written, and the card flips to
`active` with `promotion{auto:true}`. The source publishes
data only from the next crawl that selects it
(`build_catalog` skips manifest-less sources meanwhile);
trial records are never published directly. In the scheduled
workflow the merge job dispatches a crawl-only follow-up run
for the newly promoted source ids right after committing, so
publication normally lands the same day; that follow-up run has
all auto-discovery inputs false and cannot recurse.

**Demotion** (`demote`, dry-run unless `--apply`): only
auto-promoted cards (`promotion.auto`) can demote, on removals
matches (offline) or definitive new probe blocks (with a
fetcher; transient `robots_unavailable` alone never demotes).
Applying removes the allowlist entry; deleting the source's
files/history follows TAKEDOWN.md, not this command. Manual
sources are never auto-demoted here.

## Local search contract (P0 + P1 diversification)

Results also carry `profile_id` (or `null` for pre-v2 in-memory
records). Since P1, a result list holds **at most one section per
page** (URL without fragment, best-ranked section kept; FTS
over-fetches so distinct pages backfill): one long page can no
longer flood the top-k with near-duplicate sections. Ordering
within that rule is unchanged.

`search_records` / `crawler.py search` (and `search_eval.py`):

- Query is Unicode-NFKC-normalized and tokenized on
  whitespace/punctuation (quotes are separators, so
  `"Python asyncio"` is two terms, not one phrase).
- Multi-term queries use FTS5-trigram term **AND** (each term a
  quoted phrase — quote-safe for CJK), falling back to **OR** when
  AND returns 0; then an escaped-`LIKE` fallback (AND, then OR;
  `%`/`_`/`\` escaped with `ESCAPE '\'`) serves short tokens,
  including 1–2-char CJK queries trigram cannot match.
- BM25 weights in the FTS path: title 10, heading 8, heading_path 5,
  snippet 1. The LIKE path ranks by the same field weights over
  occurrence counts. Ordering is deterministic (rank/score, then id).
- Filters: `--source`, `--lang`, `--version` (all optional) apply at
  every stage. `--limit` is clamped to 1–10.
