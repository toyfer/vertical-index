#!/usr/bin/env python3
"""Plan the crawl workflow's dynamic Actions matrix (stdlib only).

Reads config/allowlist.json (optionally filtered by --sources, the
workflow_dispatch `sources` input) and prints one compact JSON line:
{"include": [{"label": ..., "sources": "id1,id2", ...}, ...]}.

Grouping: sources that share a host (www-insensitive) are kept in
the same group -- one runner then owns that host, so the shared
per-host rate limiter inside the crawler is authoritative there.
With at most --max-groups (default 20, the Free-plan parallel-job
ceiling) host-components, each component is its own matrix job
(today: 5 sources / 5 distinct hosts = 5 parallel jobs). Beyond
that, whole components are chunked into <= --max-groups groups of
roughly equal source count; a host component is never split by
chunking. Output order is source-id order, so the plan is a pure
function of the allowlist + inputs.
"""
import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from urlnorm import normalize_host  # noqa: E402

DEFAULT_MAX_GROUPS = 20


def parse_sources_filter(value):
    """'a, b,a' -> ['a', 'b'] (order-preserving, de-duplicated)."""
    out = []
    for part in str(value or "").split(","):
        sid = part.strip()
        if sid and sid not in out:
            out.append(sid)
    return out


def select_sources(allowlist, sources=""):
    """Allowlist sources (sorted by id), optionally filtered to the
    comma-separated `sources` ids. Unknown ids are an error."""
    cfgs = sorted(allowlist.get("sources", []), key=lambda c: c["id"])
    wanted = parse_sources_filter(sources)
    if not wanted:
        return cfgs
    known = {c["id"] for c in cfgs}
    unknown = [s for s in wanted if s not in known]
    if unknown:
        raise ValueError("unknown source id(s): %s" % ",".join(unknown))
    keep = set(wanted)
    return [c for c in cfgs if c["id"] in keep]


def _host_components(cfgs):
    """Connected components of sources linked by a shared host."""
    parent = {c["id"]: c["id"] for c in cfgs}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    by_host = {}
    for cfg in cfgs:
        for h in cfg.get("hosts", []):
            by_host.setdefault(normalize_host(h, True), []).append(cfg["id"])
    for sids in by_host.values():
        for other in sids[1:]:
            ra, rb = find(sids[0]), find(other)
            if ra != rb:
                parent[max(ra, rb)] = min(ra, rb)
    groups = {}
    for cfg in cfgs:  # cfgs are id-sorted, so groups stay id-ordered
        groups.setdefault(find(cfg["id"]), []).append(cfg)
    return list(groups.values())


def _label(sids, idx):
    label = "-".join(sids)
    label = re.sub(r"[^A-Za-z0-9\-]+", "-", label).strip("-")
    return label or ("group-%d" % (idx + 1))


def group_sources(cfgs, max_groups=DEFAULT_MAX_GROUPS):
    """Group sorted cfgs into <= max_groups matrix groups without
    splitting host-connected components (see module docstring)."""
    if int(max_groups) < 1:
        raise ValueError("max_groups must be >= 1, got %r" % (max_groups,))
    max_groups = int(max_groups)
    components = _host_components(list(cfgs))
    if len(components) > max_groups:
        total = sum(len(c) for c in components)
        target = -(-total // max_groups)  # ceil
        chunked, cur, cur_n = [], [], 0
        for comp in components:
            if cur and cur_n >= target:
                chunked.append(cur)
                cur, cur_n = [], 0
            cur.extend(comp)
            cur_n += len(comp)
        if cur:
            chunked.append(cur)
        components = chunked
    out = []
    for i, comp in enumerate(components):
        sids = [c["id"] for c in comp]
        hosts = sorted({normalize_host(h, True)
                        for c in comp for h in c.get("hosts", [])})
        out.append({"label": _label(sids, i),
                    "sources": ",".join(sids),
                    "source_ids": sids,
                    "hosts": hosts,
                    "n_sources": len(sids)})
    return out


def build_matrix(allowlist, sources="", max_groups=DEFAULT_MAX_GROUPS):
    selected = select_sources(allowlist, sources)
    if not selected:
        raise ValueError("no sources selected")
    return {"include": group_sources(selected, max_groups)}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="prepare_matrix.py")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--sources", default="",
                    help="comma-separated source ids (empty = all)")
    ap.add_argument("--max-groups", type=int, default=DEFAULT_MAX_GROUPS)
    args = ap.parse_args(argv)
    try:
        allowlist = json.loads((Path(args.root) / "config" / "allowlist.json")
                               .read_text(encoding="utf-8"))
        matrix = build_matrix(allowlist, args.sources, args.max_groups)
    except Exception as ex:
        print("prepare_matrix: %s" % ex, file=sys.stderr)
        return 2
    print(json.dumps(matrix, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
