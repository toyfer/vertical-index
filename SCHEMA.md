# Schema (vertical-index PoC)

Constants: `schema_version = 1` (catalog, manifest, record), `index_schema = 1`,
`snippet_max_chars = 240`. Machine-readable definitions:
`schema/index-record.schema.json`, `schema/catalog.schema.json`,
`schema/manifest.schema.json` (manifest versions require
`retention`). The `validate` command enforces the same rules
in code (including ones JSON Schema cannot express, e.g. `manifest_sha256`,
accounting sums, id recomputation, catalog↔manifest counts/sha,
`source.json` mirror equality, per-record path-prefix checks, and
complete `retention{}` presence); the test suite additionally runs
a stdlib hand JSON-Schema check over the live catalog/manifests/
records and negative controls.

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
| `snippet_strategy` | `meta_description` / `first_paragraph` / `lead` |
| `schema_version` | `1` |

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

## Manifest (`sources/<id>/manifest.json`)

`schema_version`, `source_id`, `updated_at`, `ua`, `robots_policy`
(`RFC9309`), `removals_applied`, and `versions[]` each with `version`,
`snapshot_commit` (git HEAD at build time, may be `null`), `built_at`,
`index_schema`, `stats` (`docs`, `sections`, `uncompressed_bytes`,
`gzip_bytes`, `noheadings_fallback`), `files[]` (`path`, `sha256`, `bytes`,
`records`), `crawl` (`fetched_from`, `fetched_to`, `requests` incl. robots),
`diff` (`added`/`changed`/`removed`/`unchanged` by record id/core fields),
`counts` (`fetched`/`skipped`/`failed` pages), reason tallies `skipped[]` /
`failed[]` (failed entries may carry `stopped_host: true`), and bounded
audit lists `skipped_items` / `failed_items` (≤100 per reason +
`*_items_truncated` flags), and `retention` (P0 accounting, below).

Accounting invariant: `fetched + skipped + failed` equals the number of
unique candidate URLs considered **in that run** (seeds + discovered
links, external ones counted once as `allowlist_out`). `max_pages` caps
*fetched* pages; a hard safety cap of 4× attempts bounds
non-contributing fetches; everything left in the queue is counted
`max_pages_exceeded`.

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
`retained_not_attempted_*`, and `retained_pending_gone_*` (plus
`pending_gone_pages`, strikes outstanding after the run) vs
`removed_policy_*` and `removed_gone_*` (pages and sections), plus
`partial` and the cleaning counters (`pii_redacted_records`,
`chrome_dropped_records`, `meta_transferred_records`). Audit items
(`skipped_items`/`failed_items`) carry `final_url`/`canonical_url`
when known so retention matching does not depend on the fetched
URL alone. In addition the **shrink gate** fails the source
(exit 3, no shards/manifest written, host health and pending-gone
strikes still persisted) on: `fetched=0`, >30% record or page drop
vs the prior snapshot, fetched below 20% of prior docs
(per-source minimum; skipped for explicit `--limit-pages` partial
crawls, which rely on retention), failure-rate >50% (≥5 attempts),
or >30% of prior sections removed by policy/confirmed-gone
outcomes (first-strike 404/410 pages are retained, so they do not
count). `--allow-shrink` is the operator override after review
(bypasses the gate entirely for that run).

Skip reasons: `robots_disallowed`, `robots_unavailable`, `noindex`,
`noarchive`, `nosnippet`, `allowlist_out`, `disallowed_path`, `host_stopped`,
`host_paused`, `host_cooldown`, `too_large`, `not_html`, `duplicate`,
`removed_by_removals`, `max_pages_exceeded`, `extract_error`.
Fail reasons: `http_401`, `http_403`, `http_404`, `http_410`, `http_429`,
`http_5xx`, `captcha_challenge`, `timeout`, `network_error`,
`too_many_redirects`, `extract_error`.

## Catalog (`catalog.json`)

Single entry point: `schema_version`, `updated_at` (max manifest
`updated_at`), `snippet_max_chars`, `distribution.base_url`, `sources[]`
sorted by id with `id`, `name`, `hosts`, `languages`, `status`
(`active`/`paused`), `license`, `manifest` (relative path),
`manifest_sha256` (sha256 of the manifest file bytes), `updated_at`,
`counts` (`docs`, `sections`, `skipped`, `failed`), `versions[]`
(`version`, `sections`, `docs`, `docs_path` = first shard).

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

## Local search contract (P0)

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
