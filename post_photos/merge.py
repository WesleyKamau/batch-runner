"""Merge + dedupe: many photo sources in, one manifest keyed by handle out.

Order of operations (per account; never across accounts):
1. Group by (handle, media_id). Keep the best copy: a saved copy beats a
   missing one, full resolution beats provisional (640 px), then larger long edge, more
   pixels, more bytes, an archived (Drive-located) copy, and finally source
   priority. Losers are listed in ``superseded`` with reason ``media-id-dup``.
2. Within each handle, group saved copies by sha256 and keep one
   (``content-dup``).
3. Identical bytes under different handles are kept for each account and
   flagged ``shared_content``; the same media id under different handles is
   kept per account and reported in ``cross_handle_media_ids``.
"""
import collections
from dataclasses import dataclass, field

from . import jsonio, records

SOURCE_PRIORITY = {"collector": 3, "instinct": 2, "jarvis": 1}


def _source_rank(src):
    return SOURCE_PRIORITY.get((src or "").split(":")[0], 0)


def preference(rec):
    """Sort key: bigger is better."""
    w, h = rec.get("width") or 0, rec.get("height") or 0
    return (rec.get("status") == "saved", records.RES_RANK.get(rec.get("resolution"), 0),
            rec.get("max_edge") or 0, w * h, rec.get("bytes") or 0,
            bool(rec.get("drive_file_id")), _source_rank(rec.get("source")))


@dataclass
class MergeResult:
    records: list
    superseded: list = field(default_factory=list)
    cross_handle_media_ids: list = field(default_factory=list)
    shared_content_groups: int = 0
    input_counts: dict = field(default_factory=dict)


def _inherit_location(winner, losers):
    if winner.get("drive_file_id"):
        return
    for l in losers:
        if l.get("drive_file_id") and l.get("sha256") and l.get("sha256") == winner.get("sha256"):
            winner["drive_file_id"], winner["archive"] = l["drive_file_id"], l.get("archive")
            return


def merge_records(recs):
    superseded = []
    by_key = collections.defaultdict(list)
    for r in recs:
        if not r.get("handle") or not r.get("media_id"):
            continue
        by_key[(r["handle"], r["media_id"])].append(r)

    kept = []
    for key, group in by_key.items():
        group.sort(key=preference, reverse=True)
        win = dict(group[0])
        _inherit_location(win, group[1:])
        kept.append(win)
        superseded += [{"reason": "media-id-dup", "kept": key, "record": g} for g in group[1:]]

    # content-hash dedupe inside each handle (saved copies only)
    by_content = collections.defaultdict(list)
    out = []
    for r in kept:
        if r.get("status") == "saved" and r.get("sha256"):
            by_content[(r["handle"], r["sha256"])].append(r)
        else:
            out.append(r)
    for (handle, _sha), group in by_content.items():
        group.sort(key=preference, reverse=True)
        out.append(group[0])
        superseded += [{"reason": "content-dup", "kept": (handle, group[0]["media_id"]), "record": g}
                       for g in group[1:]]

    # cross-account observations (reported, never deduped)
    sha_handles = collections.defaultdict(set)
    mid_handles = collections.defaultdict(set)
    for r in out:
        if r.get("status") == "saved" and r.get("sha256"):
            sha_handles[r["sha256"]].add(r["handle"])
        mid_handles[r["media_id"]].add(r["handle"])
    shared = {s for s, hs in sha_handles.items() if len(hs) > 1}
    for r in out:
        r["shared_content"] = r.get("sha256") in shared
    cross = sorted(m for m, hs in mid_handles.items() if len(hs) > 1)

    out.sort(key=lambda r: (r["handle"].lower(), r["handle"], r["media_id"]))
    final = [{k: r.get(k) for k in records.FIELDS} for r in out]
    return MergeResult(final, superseded, cross, len(shared))


def load_source(path, default_source=None):
    """Read one manifest file into normalized photo records.

    Attempt/event rows (``complete``, ``mirror-error``...) are skipped; only
    photo rows (saved, or per-image failures) become records.
    """
    out = []
    for raw in jsonio.iter_jsonl(path):
        state = raw.get("state")
        if state is not None and state not in ("saved", "image-fetch-failed", "image-missing"):
            continue
        if state == "image-fetch-failed" and not records.media_id_from_file(raw.get("file")):
            continue
        out.append(records.normalize(raw, default_source=default_source))
    return out


def merge_files(sources, out_path, superseded_path=None):
    """``sources``: list of (path, default_source or None)."""
    recs, counts = [], {}
    for path, src in sources:
        loaded = load_source(path, src)
        counts[path] = len(loaded)
        recs += loaded
    res = merge_records(recs)
    res.input_counts = counts
    jsonio.write_jsonl_atomic(out_path, res.records)
    if superseded_path:
        jsonio.write_jsonl_atomic(superseded_path, [
            {"reason": s["reason"], "kept_handle": s["kept"][0], "kept_media_id": s["kept"][1],
             **{f"dropped_{k}": s["record"].get(k) for k in ("handle", "media_id", "source", "width",
                                                              "height", "bytes", "sha256", "drive_file_id",
                                                              "archive", "status")}}
            for s in res.superseded])
    return res

