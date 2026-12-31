#!/usr/bin/env python3
"""Build the browser-loadable web search index for the GitHub Pages test UI.

Reads catalog.json -> each source/version docs.jsonl.gz (falling back to the
source manifest's file list), whitelists only the existing public record
fields, and emits per-source compact JSON shards plus meta.json into the
output directory (normally _site/search/, assembled by the Pages workflow;
the generated shards are never committed — see .gitignore).

Metadata-only invariant: the output contains only URL / title / heading /
heading_path / snippet (<=240 chars) / lang / source / version metadata.
Full text is never read beyond the already-published section records and
never copied; fields such as hash/page_hash/license-per-record are dropped
(license + profile_id move to the shard/meta level, where they are shared).

Compact shard encoding (reconstructed by web/core.mjs normalizeRecord):
  i=id, u=url, t=title, s=snippet, l=lang (if non-empty), lm=lastmod (if set)
  hp  = full heading_path when hp[0] != title
  hpt = heading_path[1:] when hp[0] == title (title is prepended on load;
        absent hp+hpt means heading_path was exactly [title])
  h   = heading, omitted when heading == heading_path[-1]
Shard wrapper carries source/version/profile_id/license so per-record
repetition is unnecessary. Output is deterministic: sources and versions
are sorted, record order is the published (id-sorted) order, JSON key order
is fixed, and no timestamps or output paths are embedded.
"""
import argparse
import gzip
import hashlib
import json
import sys
from pathlib import Path

PROHIBITED_KEYS = {
    "text", "body", "content", "html", "raw", "markdown", "full_text",
    "paragraphs", "page_text", "article_text",
}
# Compact keys allowed in emitted shard records (the whitelist).
OUTPUT_RECORD_KEYS = {"i", "u", "t", "h", "hp", "hpt", "s", "l", "lm"}


def compact_record(rec):
    title = rec["title"]
    heading_path = list(rec.get("heading_path") or [title])
    out = {"i": rec["id"], "u": rec["url"], "t": title}
    if heading_path == [title]:
        pass
    elif heading_path and heading_path[0] == title:
        out["hpt"] = heading_path[1:]
    else:
        out["hp"] = heading_path
    if heading_path and rec.get("heading") != heading_path[-1]:
        out["h"] = rec["heading"]
    elif not heading_path and rec.get("heading"):
        out["h"] = rec["heading"]
    out["s"] = rec["snippet"]
    if rec.get("lang"):
        out["l"] = rec["lang"]
    if rec.get("lastmod"):
        out["lm"] = rec["lastmod"]
    return out


def read_records(root, catalog_source, version_entry):
    """Read all docs.jsonl.gz files for one source/version."""
    paths = []
    docs_path = version_entry.get("docs_path") if version_entry else None
    if docs_path:
        paths = [root / docs_path]
    else:
        manifest_path = root / catalog_source["manifest"]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        version = version_entry["version"] if version_entry else "current"
        for v in manifest.get("versions", []):
            if v.get("version") == version:
                for f in v.get("files", []):
                    if f.get("path", "").endswith(".jsonl.gz"):
                        paths.append(root / f["path"])
    records = []
    for p in sorted(paths, key=lambda x: str(x)):
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    records.append(json.loads(line))
    return records


def page_key(rec):
    url = rec.get("canonical_url") or rec.get("url") or ""
    return url.split("#", 1)[0]


def build(root, out_dir):
    root = Path(root)
    out_dir = Path(out_dir)
    catalog = json.loads((root / "catalog.json").read_text(encoding="utf-8"))
    snippet_max = int(catalog.get("snippet_max_chars", 240))
    out_dir.mkdir(parents=True, exist_ok=True)

    shards_meta = []
    seen_ids = set()
    total_records = 0
    total_pages = 0
    language_counts = {}
    catalog_sources = []

    for src in sorted(catalog.get("sources", []), key=lambda s: s["id"]):
        catalog_sources.append({
            "id": src["id"], "name": src.get("name", src["id"]),
            "hosts": src.get("hosts", []), "languages": src.get("languages", []),
            "status": src.get("status", ""), "profile_id": src.get("profile_id", ""),
            "license": src.get("license", {}),
        })
        versions = sorted(src.get("versions", []), key=lambda v: v["version"]) or [{}]
        for vent in versions:
            version = vent.get("version", "current")
            records = read_records(root, src, vent)
            compact = []
            pages = set()
            for rec in records:
                if len(rec.get("snippet", "")) > snippet_max:
                    raise ValueError(f"snippet exceeds {snippet_max} chars in record {rec.get('id')}")
                bad = PROHIBITED_KEYS & set(rec.keys())
                if bad:
                    raise ValueError(f"prohibited field(s) {sorted(bad)} in record {rec.get('id')}")
                if rec["id"] in seen_ids:
                    raise ValueError(f"duplicate record id {rec['id']}")
                seen_ids.add(rec["id"])
                pages.add(page_key(rec))
                language_counts[rec.get("lang", "")] = language_counts.get(rec.get("lang", ""), 0) + 1
                c = compact_record(rec)
                assert set(c.keys()) <= OUTPUT_RECORD_KEYS
                compact.append(c)
            fname = f"records-{src['id']}-{version}.json"
            payload = {
                "source": src["id"],
                "version": version,
                "profile_id": src.get("profile_id", ""),
                "license": src.get("license", {}),
                "records": compact,
            }
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
            data = text.encode("utf-8")
            (out_dir / fname).write_bytes(data)
            total_records += len(compact)
            total_pages += len(pages)
            shards_meta.append({
                "source": src["id"],
                "source_name": src.get("name", src["id"]),
                "version": version,
                "profile_id": src.get("profile_id", ""),
                "license": src.get("license", {}),
                "hosts": src.get("hosts", []),
                "file": fname,
                "records": len(compact),
                "pages": len(pages),
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "docs": vent.get("docs"),
                "updated_at": src.get("updated_at", ""),
            })

    meta = {
        "web_index_version": 1,
        "generated_by": "scripts/build_web_index.py",
        "catalog_updated_at": catalog.get("updated_at", ""),
        "catalog_schema_version": catalog.get("schema_version"),
        "snippet_max_chars": snippet_max,
        "total_records": total_records,
        "total_pages": total_pages,
        "total_bytes": sum(s["bytes"] for s in shards_meta),
        "languages": sorted(k for k in language_counts if k),
        "language_counts": dict(sorted(language_counts.items())),
        "sources": catalog_sources,
        "shards": shards_meta,
    }
    (out_dir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return meta


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    default_root = Path(__file__).resolve().parents[1]
    ap.add_argument("--root", default=str(default_root))
    ap.add_argument("--out", required=True, help="output directory (e.g. _site/search)")
    args = ap.parse_args(argv)
    meta = build(args.root, args.out)
    summary = {
        "out": args.out,
        "total_records": meta["total_records"],
        "total_pages": meta["total_pages"],
        "total_bytes": meta["total_bytes"],
        "shards": [
            {"file": s["file"], "records": s["records"], "pages": s["pages"], "bytes": s["bytes"]}
            for s in meta["shards"]
        ],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
