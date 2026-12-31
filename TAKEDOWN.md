# Takedown / removal procedure

This repository stores only short index records (URL, title, headings,
≤240-char snippets, metadata) derived from public documentation pages.
Even so, we honour removal requests promptly.

## How to request a removal or a correction

Open a GitHub issue on `toyfer/vertical-index` using the public form
[`.github/ISSUE_TEMPLATE/takedown.yml`](.github/ISSUE_TEMPLATE/takedown.yml)
(or a plain issue / contact the repository owner through GitHub) with:

- the URL(s) or domain(s) concerned (required),
- the indexed source if known (optional),
- the request type: removal (takedown) or correction (wrong snippet,
  title, attribution, or license link),
- the reason category (copyright, privacy/personal data, terms violation,
  other — please do not include sensitive personal data in the issue),
- whether you require history rewrite (the default for removals, see
  below) or accept a plain deletion commit,
- optional evidence links (e.g. the upstream page showing the correct
  attribution or the restrictive signal).

**No personal contact details are required publicly** — do not post
your email address, phone number, or other personal data in the issue;
any follow-up happens in the issue thread. Handling is best-effort:
we aim to acknowledge within a few days and complete the removal or
correction in the next rebuild, sooner for personal-data or clear
rights issues. If the underlying problem is on the publisher's own
site (e.g. their page shows the wrong content), we may point you to
the publisher and, where appropriate, open an issue on their side —
this does not replace removing the content from this index on
request.

## What we can and cannot guarantee

- **What we commit to in this repository:** removal or correction in
  the currently published version (`HEAD`, the distributed
  catalog/shards), and a best-effort history rewrite (below) to
  purge the data from this repository's history.
- **Not guaranteed / cannot be recalled:** copies that third parties
  have already fetched, cloned, forked, or cached — including forks,
  local clones, GitHub or CDN caches, and anything copied elsewhere.
  Once data has left this repository we cannot recall or erase those
  copies, and we **do not promise global deletion**.
- **GitHub DMCA (separate track):** rightsholders may also file a
  DMCA notice directly with GitHub instead of (or in addition to)
  opening an issue here. A DMCA can trigger repo-level action by
  GitHub (e.g. disabling access to the repository or affected
  content) that takes precedence over our issue-driven process and
  is outside our control. Issue-driven takedown remains a
  best-effort, good-faith procedure — please do not read it as a
  guarantee of global erasure.

## Default remedy: history rewrite

A normal `git rm` commit is **not** sufficient, because deleted snippets
would remain in earlier commits, forks, and caches. The default procedure
therefore is:

1. Add the URL/domain to `removals.json` permanently (non-sensitive reason
   category only; removals are applied on every crawl and build, and CI
   fails if a stored record matches). Under the proposed auto-discovery
   design (DESIGN §11.2), `removals.json` is also checked before a
   candidate can be promoted, so a removed source is not automatically
   re-added.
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
GitHub-side caches may be affected. As stated above, this is
best-effort: content already fetched, cloned, forked, or cached by
third parties (or by GitHub/CDNs) cannot be guaranteed erased or
recalled — for large-scale leakage we will also contact GitHub Support
about cache removal, but global deletion is not promised. Corrections
(wrong snippet/title/attribution/license link) are fixed by updating
the source metadata and rebuilding/re-crawling; use the same issue
form and choose the correction type.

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
affected pages are recorded as skipped in the manifest. If you add or
change such a directive, previously indexed pages from the affected
URL are demoted/removed on the next crawl that observes the change
(policy outcomes delete prior records immediately in that rebuild;
see the retention rules in `SCHEMA.md`) — i.e. auto-demote happens at
crawl time, not instantly. Under the approved opt-out policy
(DESIGN §11.1, implementation proposed), a stricter `max-snippet`
directive will also cap or suppress snippet indexing.
