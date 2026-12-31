# Takedown / removal procedure

This repository stores only short index records (URL, title, headings,
≤240-char snippets, metadata) derived from public documentation pages.
Even so, we honour removal requests promptly.

## How to request a removal

Open a GitHub issue on `toyfer/vertical-index` (or contact the repository
owner through GitHub) with:

- the URL(s) or domain(s) to remove,
- the reason category (copyright, privacy/personal data, terms violation,
  other — please do not include sensitive personal data in the issue),
- whether you require history rewrite (the default, see below) or accept a
  plain deletion commit.

We aim to acknowledge within a few days and complete the removal in the
next rebuild, sooner for personal-data or clear rights issues.

## Default remedy: history rewrite

A normal `git rm` commit is **not** sufficient, because deleted snippets
would remain in earlier commits, forks, and caches. The default procedure
therefore is:

1. Add the URL/domain to `removals.json` permanently (non-sensitive reason
   category only; removals are applied on every crawl and build, and CI
   fails if a stored record matches).
2. Rebuild the affected source (`python3 scripts/crawler.py build`) and
   confirm the records are gone from the shards, catalog, and manifests.
3. Rewrite history to purge the removed data from all commits — e.g.
   `git filter-repo` removing the affected paths/blobs, or re-initialising
   history from a sanitized tree as an orphan branch — then force-push all
   branches and tags and garbage-collect old objects.
4. Regenerate `catalog.json` / manifests / sha256 values from the rewritten
   history and confirm a subsequent crawl does not re-add the removed
   content (`removals.json` is the permanent guard; remove the domain from
   `config/allowlist.json` too if the whole source is being withdrawn).
5. Keep the audit record (date, target, action taken) in a private
   operational log, not in this public repository.

History rewrite is destructive and cannot be undone; forks, stars, and
GitHub-side caches may be affected. Content already copied by third parties
or cached by GitHub cannot be guaranteed erased — for large-scale leakage
we will also contact GitHub Support about cache removal.

## Exceptions (ordinary deletion commit)

An ordinary commit is acceptable only when:

- the removal is non-sensitive routine maintenance (page disappeared,
  out-of-scope cleanup, old version retirement) involving public
  information only, or
- the requester explicitly accepts history retention.

`removals.json` is still updated and the rebuild + commit message records
the reason. Requests involving personal data, secrets, or an explicit
rights-holder deletion demand always use the history-rewrite default.

## Robots / opt-out without a takedown

Site operators can also exclude themselves without contacting us:
`noindex` / `noarchive` / `nosnippet` meta directives or `X-Robots-Tag`
headers, and `robots.txt` disallows, are honoured on every crawl and the
affected pages are recorded as skipped in the manifest.
