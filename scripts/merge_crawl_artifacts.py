#!/usr/bin/env python3
"""Merge per-group crawl artifacts into the checked-out tree (stdlib).

The crawl workflow's matrix jobs each run the serial-in-effect
crawler for one source group on its own runner and upload a small
artifact (result summary JSON, per-source manifest + shards,
per-source _state slices; see .github/workflows/crawl.yml). This
script is the single-writer merge job's first step:

- artifacts are processed in artifact-name order, sources in
  source-id order -- download order never affects the result;
- a source's manifest/shards are copied only when its crawl
  summary reports success (the per-source shrink gate already ran
  in the crawl job, before anything was written there), and only
  when every file the artifact manifest lists is present;
- failed/gated/missing sources keep their base snapshot in the
  tree (existing retention semantics), while their hosts health
  and pending-gone slices still merge -- exactly what the serial
  crawler persists for a gate-failed source;
- hosts.json is merged per host entry (only hosts owned by the
  artifact's sources), pending-gone/conditional per source slice;
  merged _state `updated_at` is the newest timestamp among the
  inputs, a pure function of the artifacts;
- nothing else is written: catalog regeneration (`crawler.py
  build`), validation and the commit decision stay explicit
  workflow steps.

Prints (and, when $GITHUB_OUTPUT is set, appends) a summary:
{all_ok, ok_sources, failed_sources, missing_sources, ...}.
Exit 0 whenever a merge was performed, including partial failure
(all_ok=false; the workflow persists _state only, then fails);
exit 1 only for unreadable/corrupt inputs where no safe merge
exists. No secrets are handled or emitted.
"""
import argparse
import copy
import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import crawler  # noqa: E402
from prepare_matrix import select_sources  # noqa: E402


def _read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def _effective_dir(path):
    """Artifact dir, tolerating an extra `artifact/` nesting level
    from upload-artifact path handling."""
    if (path / "meta.json").exists() or (path / "result.json").exists():
        return path
    nested = path / "artifact"
    if (nested / "meta.json").exists() or (nested / "result.json").exists():
        return nested
    return path


def _artifact_dirs(artifacts_dir):
    base = Path(artifacts_dir)
    if (base / "meta.json").exists() or (base / "result.json").exists():
        return [_effective_dir(base)]
    if not base.is_dir():
        return []
    out = []
    for child in sorted(base.iterdir(), key=lambda p: p.name):
        if child.is_dir():
            out.append(_effective_dir(child))
    return out


def _group_source_ids(adir, meta, summary_sources):
    raw = meta.get("sources") if isinstance(meta, dict) else None
    if isinstance(raw, str):
        ids = [s.strip() for s in raw.split(",") if s.strip()]
        if ids:
            return ids
    if isinstance(raw, list) and raw:
        return [str(s) for s in raw]
    if summary_sources:
        return sorted(summary_sources)
    src_root = adir / "sources"
    if src_root.is_dir():
        return sorted(p.name for p in src_root.iterdir() if p.is_dir())
    return []


def _latest_iso(values):
    best = None
    for v in values:
        dt = crawler._parse_iso_z(v) if isinstance(v, str) else None
        if dt is not None and (best is None or dt > best):
            best = dt
    return best


def _manifest_files_present(adir, sid):
    man = _read_json(adir / "sources" / sid / "manifest.json")
    if not isinstance(man, dict):
        return False
    for version in man.get("versions", []):
        for f in version.get("files", []):
            rel = f.get("path") if isinstance(f, dict) else None
            if not rel or not (adir / rel).is_file():
                # Files are stored repo-relative (sources/<sid>/...)
                # inside the artifact, mirroring the repo layout.
                return False
    return True


def _copy_source_tree(adir, root, sid):
    src = adir / "sources" / sid
    dst = Path(root) / "sources" / sid
    dst.mkdir(parents=True, exist_ok=True)
    if (src / "versions").is_dir():
        # Replace wholesale so stale shards from the base snapshot
        # (e.g. a different chunking) cannot survive the merge.
        shutil.rmtree(dst / "versions", ignore_errors=True)
        shutil.copytree(src / "versions", dst / "versions")
    for name in ("manifest.json", "source.json"):
        if (src / name).is_file():
            shutil.copy2(src / name, dst / name)


def merge_artifacts(root, artifacts_dir, sources=""):
    root = Path(root)
    allowlist = crawler.load_allowlist(root)
    selected = select_sources(allowlist, sources)
    selected_by_id = {c["id"]: c for c in selected}
    hosts_state = crawler.load_hosts_state(root)
    pending_state = crawler.load_pending_gone(root)
    conditional_state = crawler.load_conditional_state(root)
    updated_candidates = {"hosts": [hosts_state.get("updated_at")],
                          "pending": [pending_state.get("updated_at")],
                          "conditional": [conditional_state.get("updated_at")]}
    ok, failed, processed, labels = [], [], set(), []
    for adir in _artifact_dirs(artifacts_dir):
        meta = _read_json(adir / "meta.json", {}) or {}
        if meta.get("label"):
            labels.append(str(meta["label"]))
        result = _read_json(adir / "result.json")
        summary_sources = {}
        if isinstance(result, dict) and isinstance(result.get("sources"), dict):
            summary_sources = result["sources"]
        art_hosts = _read_json(adir / "state" / "hosts.json") or \
            _read_json(adir / "hosts.json") or {}
        art_pending = _read_json(adir / "state" / "pending-gone.json") or \
            _read_json(adir / "pending-gone.json") or {}
        art_conditional = _read_json(adir / "state" / "conditional.json") or \
            _read_json(adir / "conditional.json") or {}
        if isinstance(art_hosts, dict):
            updated_candidates["hosts"].append(art_hosts.get("updated_at"))
        if isinstance(art_pending, dict):
            updated_candidates["pending"].append(art_pending.get("updated_at"))
        if isinstance(art_conditional, dict):
            updated_candidates["conditional"].append(
                art_conditional.get("updated_at"))
        art_hosts_map = art_hosts.get("hosts") if isinstance(art_hosts, dict) else None
        art_pending_map = art_pending.get("sources") \
            if isinstance(art_pending, dict) else None
        art_conditional_map = art_conditional.get("sources") \
            if isinstance(art_conditional, dict) else None
        for sid in sorted(set(_group_source_ids(adir, meta, summary_sources))):
            cfg = selected_by_id.get(sid)
            if cfg is None or sid in processed:
                continue
            processed.add(sid)
            # --- shared-state slices merge for attempted sources
            # (success, gate-failure and crawl-error alike; a
            # crawl-error source's slices equal the base slices,
            # so replacing them is a no-op) ---
            if isinstance(art_hosts_map, dict):
                for h in cfg.get("hosts", []):
                    hk = crawler.normalize_host(h, True)
                    if hk in art_hosts_map:
                        hosts_state.setdefault("hosts", {})[hk] = \
                            copy.deepcopy(art_hosts_map[hk])
            if isinstance(art_pending_map, dict) and sid in art_pending_map:
                pending_state.setdefault("sources", {})[sid] = \
                    copy.deepcopy(art_pending_map[sid])
            if isinstance(art_conditional_map, dict) and \
                    sid in art_conditional_map:
                conditional_state.setdefault("sources", {})[sid] = \
                    copy.deepcopy(art_conditional_map[sid])
            # --- index data only for gate-passed sources ---
            entry = summary_sources.get(sid)
            sid_ok = isinstance(entry, dict) and "error" not in entry \
                and _manifest_files_present(adir, sid)
            if sid_ok:
                _copy_source_tree(adir, root, sid)
                ok.append(sid)
            else:
                failed.append(sid)
    missing = sorted(set(selected_by_id) - processed)
    failed = sorted(set(failed) | set(missing))
    ok = sorted(set(ok))
    all_ok = bool(selected) and not failed and set(ok) == set(selected_by_id)
    # Single-writer state persistence, at the newest input time.
    crawler.save_hosts_state(root, hosts_state,
                             at=_latest_iso(updated_candidates["hosts"]))
    crawler.save_pending_gone(root, pending_state,
                              at=_latest_iso(updated_candidates["pending"]))
    crawler.save_conditional_state(
        root, conditional_state,
        at=_latest_iso(updated_candidates["conditional"]))
    return {"all_ok": all_ok, "ok_sources": ok,
            "failed_sources": failed, "missing_sources": missing,
            "selected_sources": sorted(selected_by_id),
            "artifacts": labels}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="merge_crawl_artifacts.py")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--artifacts", default="artifacts")
    ap.add_argument("--sources", default="",
                    help="comma-separated source ids (empty = all)")
    args = ap.parse_args(argv)
    try:
        summary = merge_artifacts(args.root, args.artifacts, args.sources)
    except Exception as ex:
        import traceback
        traceback.print_exc()
        print("merge_crawl_artifacts: %s" % ex, file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
    gh_output = os.environ.get("GITHUB_OUTPUT")
    if gh_output:
        with open(gh_output, "a", encoding="utf-8") as fh:
            fh.write("all_ok=%s\n" % ("true" if summary["all_ok"] else "false"))
            fh.write("ok_sources=%s\n" % ",".join(summary["ok_sources"]))
            fh.write("failed_sources=%s\n" % ",".join(summary["failed_sources"]))
            fh.write("missing_sources=%s\n" % ",".join(summary["missing_sources"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
