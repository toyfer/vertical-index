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
python3 -m unittest discover -s tests          # 74 tests, no network
python3 scripts/crawler.py crawl --source python --limit-pages 20
python3 scripts/crawler.py validate            # CI gates (schema/robots/size/secrets/PII…)
python3 scripts/crawler.py search "Python asyncio" --limit 5
python3 scripts/crawler.py search "通知" --source digital-agency --lang ja
python3 scripts/search_eval.py                 # local search recall eval (37 queries)
```

Commands: `crawl` (fetch + extract + deterministic build; partial
crawls retain prior records and a shrink gate protects the published
snapshot — see SCHEMA.md), `build`/`index` (rebuild
shards/manifests/catalog from existing records, applying
`removals.json` and the PII/chrome cleaning pass), `validate`,
`search` (NFKC tokenized multi-term AND→OR FTS5 trigram with escaped
LIKE fallback for short/CJK queries; `--source/--lang/--version`
filters; see the search contract in SCHEMA.md), `heartbeat` (touch
`updated_at` timestamps; used by CI to avoid the 60-day
scheduled-workflow disable).

## Layout

```
catalog.json                 single entry point → sources → manifests → shards
config/allowlist.json        sources, seeds, path prefixes, license, rate, max_pages
sources/<id>/source.json     per-source mirror of its allowlist entry
sources/<id>/manifest.json   snapshot stats, files+sha256, diff, skipped/failed accounting
sources/<id>/versions/current/docs.jsonl.gz   section records (id-sorted, gzip mtime=0)
_state/hosts.json            crawler operational state (fingerprints, health, robots cache summary)
_state/pending-gone.json     two-strike 404/410 confirmation strikes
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
(`robots_unavailable`, ≤500 KiB, manual redirects capped at 5, cached
≤24 h); 401/403/429/CAPTCHA-like challenges stop the host, and a
`Retry-After` response sets the host cooldown. A page that was not
successfully fetched (transient failure, host stop/cooldown,
`--limit-pages` cap, or simply unseen) keeps its previously published
records; only policy outcomes (robots disallow, noindex/noarchive/
nosnippet, removals) remove records immediately, while a 404/410
removes them only after a second consecutive encounter (pending
strikes in `_state/pending-gone.json`, shown in each manifest's
always-present `retention` block), and an anomaly shrink gate
fails the run before anything destructive is written. No cookies, credentials, or page bodies are stored.

## Takedown

See [`TAKEDOWN.md`](TAKEDOWN.md). Default remedy is history rewrite
(`removals.json` + `git filter-repo` / orphan re-initialisation + force-push),
not an ordinary delete commit.

## Limits & status

PoC caps: ≤70 fetched pages/source (50 for RFC), ≤1 req/s/host (and any
stricter `Crawl-delay`), 18 s timeout, ≤2 MB page responses (robots.txt
≤500 KiB), ≤5 manually-followed, robots-checked redirects, snippet
≤240 chars, record ≤4 KiB, shard files ≤25 MB target.

Status after the P0 fixes (live recrawl of python + rfc on 2026-12-31,
other sources regenerated by deterministic `build`): 4,241 section
records, 0 failed pages in the recrawls:

| source | pages | sections | gz | failed |
|---|---|---|---|---|
| python | 72 | 590 | 107 KiB | 0 |
| mdn | 70 | 880 | 163 KiB | 0 |
| cloudflare | 60 | 892 | 141 KiB | 0 |
| digital-agency | 60 | 841 | 195 KiB | 0 |
| rfc | 50 | 1,038 | 183 KiB | 0 |

(The python page count includes 2 retained prior-snapshot pages not
reached by the recrawl's BFS; see the manifest `retention` block.
Python sections dropped from 832 to 590 because 245 Sphinx chrome
sections — `Navigation` ×140, `This page` ×64, `Next topic` ×41 —
are now excluded at extraction, with 68 meta-description snippets
moved onto their intended first sections.)

Rebuild is byte-identical (verified by hashing shards/catalog/
manifests across two `build` runs); `validate` passes with **zero
errors and zero warnings** (the 10 RFC author-address emails are now
redacted at extraction/storage and any email pattern is a hard
validation error). Local search eval (`search_eval.py`, 37 queries):
recall@5 improved from 18/37 ≈ 0.49 (phrase-only search) to 30/37 ≈
0.81 under the P0 search contract; the remaining misses are coverage/
ranking (e.g. no dedicated asyncio page within the 70-page Python
cap), not zero-hit multiword queries. See `docs/DESIGN.md` §9 for the
full acceptance gates. Code is MIT ([`LICENSE`](LICENSE)); index
records follow each source's license above.
