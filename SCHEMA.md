# Schema (vertical-index PoC)

Constants: `schema_version = 1` (catalog, manifest, record), `index_schema = 1`,
`snippet_max_chars = 240`. Machine-readable definitions:
`schema/index-record.schema.json`, `schema/catalog.schema.json`,
`schema/manifest.schema.json`. The `validate` command enforces the same rules
in code (including ones JSON Schema cannot express, e.g. `manifest_sha256`,
accounting sums, id recomputation).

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
`*_items_truncated` flags).

Accounting invariant: `fetched + skipped + failed` equals the number of
unique candidate URLs considered (seeds + discovered links, external ones
counted once as `allowlist_out`). `max_pages` caps *fetched* pages; a hard
safety cap of 4× attempts bounds non-contributing fetches; everything left
in the queue is counted `max_pages_exceeded`.

Skip reasons: `robots_disallowed`, `robots_unavailable`, `noindex`,
`noarchive`, `nosnippet`, `allowlist_out`, `disallowed_path`, `host_stopped`,
`host_paused`, `too_large`, `not_html`, `duplicate`, `removed_by_removals`,
`max_pages_exceeded`, `extract_error`.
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
(`fetched_at`, `http_status`, `sha256`, `policy`, `ttl_hours`; never the
robots.txt body), `health` (`last_checked_at`, `last_success_at`,
`last_status`, `consecutive_failures`, `cooldown_until` ≤7 days bounded
backoff 6h→24h→72h→168h, `paused`, `pause_reason`). Health is updated on
every run; fingerprints only on success (DESIGN §5.5). Pause: 2 consecutive
`robots_unavailable`, or ≥3 consecutive failures; manual unpause via
`--force-unpause` / workflow input.
