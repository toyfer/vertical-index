# vertical-index

Public vertical index for selected documentation sources: an allowlist-only,
robots-compliant crawler that stores **index records only** — URL, title,
heading path, a short snippet (≤240 chars), and metadata per section — never
full page text. A thin reader (a separate repository, `vertical-index-mcp`,
not part of this PoC) can search these records and fetch the original page
on demand.

Design: [`docs/DESIGN.md`](docs/DESIGN.md). Implementation notes and
deviations: [`docs/IMPLEMENTATION.md`](docs/IMPLEMENTATION.md).
Schema: [`SCHEMA.md`](SCHEMA.md). Removal requests: [`TAKEDOWN.md`](TAKEDOWN.md).

## Quickstart

No third-party dependencies: Python 3.11+ standard library only.

```sh
python3 -m unittest discover -s tests          # 31 tests, no network
python3 scripts/crawler.py crawl --source python --limit-pages 20
python3 scripts/crawler.py validate            # CI gates (schema/robots/size/secrets…)
python3 scripts/crawler.py search "asyncio" --limit 5
python3 scripts/search_eval.py                 # local FTS5 recall smoke eval
```

Commands: `crawl` (fetch + extract + deterministic build), `build`/`index`
(rebuild shards/manifests/catalog from existing records, applying
`removals.json`), `validate`, `search` (local SQLite FTS5 trigram with
short-query LIKE fallback), `heartbeat` (touch `updated_at` timestamps;
used by CI to avoid the 60-day scheduled-workflow disable).

## Layout

```
catalog.json                 single entry point → sources → manifests → shards
config/allowlist.json        sources, seeds, path prefixes, license, rate, max_pages
sources/<id>/source.json     per-source mirror of its allowlist entry
sources/<id>/manifest.json   snapshot stats, files+sha256, diff, skipped/failed accounting
sources/<id>/versions/current/docs.jsonl.gz   section records (id-sorted, gzip mtime=0)
_state/hosts.json            crawler operational state (fingerprints, health, robots cache summary)
removals.json                permanent removals (applied on every crawl/build)
schema/*.schema.json         JSON Schemas for record/catalog/manifest
scripts/crawler.py           crawl/build/validate/search CLI
scripts/extract.py           heading-section extraction + snippet generation
scripts/urlnorm.py           URL normalization (DESIGN §3.10)
scripts/robots9309.py        RFC 9309 robots parser
scripts/search_eval.py       local search-quality smoke eval
.github/workflows/crawl.yml  weekly + manual crawl, gated commit
```

Distribution base URL is abstracted: all paths in catalog/manifests are
repo-relative and resolve against `distribution.base_url`
(default `https://raw.githubusercontent.com/toyfer/vertical-index/main/`).
Switching to GitHub Pages / R2 / a Worker proxy needs no schema change.

## Allowlist & licenses (PoC sources)

| source | hosts | license | attribution |
|---|---|---|---|
| python | docs.python.org | PSF-2.0 | Python Software Foundation |
| mdn | developer.mozilla.org | CC-BY-SA-2.5 | MDN contributors / Mozilla |
| cloudflare | developers.cloudflare.com | Cloudflare Website Terms (robots.txt `search=yes`) | Cloudflare, Inc. |
| digital-agency | digital.go.jp | JP Government Standard Terms | デジタル庁 (Digital Agency) |
| rfc | rfc-editor.org | IETF Trust Legal Provisions | IETF Trust / RFC Editor |

Only these hosts/path-prefixes are crawled. Every page outcome is accounted
in the manifest as `fetched`, `skipped`, or `failed` with a reason code —
nothing is silently dropped. Robots.txt failures are fail-closed
(`robots_unavailable`); 401/403/429/CAPTCHA-like challenges stop the host.
No cookies, credentials, or page bodies are stored.

## Takedown

See [`TAKEDOWN.md`](TAKEDOWN.md). Default remedy is history rewrite
(`removals.json` + `git filter-repo` / orphan re-initialisation + force-push),
not an ordinary delete commit.

## Limits & status

PoC caps: ≤70 fetched pages/source (50 for RFC), ≤1 req/s/host (and any
stricter `Crawl-delay`), 18 s timeout, ≤2 MB responses, ≤5 redirects,
snippet ≤240 chars, record ≤4 KiB, shard files ≤25 MB target.

Status: PoC data built by live crawl on 2026-12-31 (310 fetched pages,
4,483 section records, ~0.84 MB gz total, 0 failed pages):

| source | pages | sections | gz | failed |
|---|---|---|---|---|
| python | 70 | 832 | 144 KiB | 0 |
| mdn | 70 | 880 | 164 KiB | 0 |
| cloudflare | 60 | 892 | 144 KiB | 0 |
| digital-agency | 60 | 841 | 196 KiB | 0 |
| rfc | 50 | 1,038 | 184 KiB | 0 |

Rebuild is byte-identical (verified by hashing shards/catalog/manifests
across two `build` runs); `validate` passes with no errors (10 email-pattern
warnings on public RFC author-address snippets). Local FTS5 smoke eval:
5/6 queries hit at top-5 (recall@5 ≈ 0.83; the misses are coverage, e.g.
no dedicated asyncio page within the 70-page Python cap). See
`docs/DESIGN.md` §9 for the full acceptance gates. Code is MIT
([`LICENSE`](LICENSE)); index records follow each source's license above.
