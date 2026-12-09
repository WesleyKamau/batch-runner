"""Archive tools: where each photo physically lives on Drive, and spot checks.

``build_index`` maps (handle, file) -> the Drive zip holding it, from the batch
``*-index.json`` files and (optionally) by listing zips without an index.
``spot_check`` re-hashes a random sample of a zip's photos against the
manifest; it re-checks an existing archive independently.
"""
import collections
import hashlib
import json
import os
import random
import zipfile



def _tmp_dir(work_dir):
    d = os.path.join(work_dir, "archive-tmp")
    os.makedirs(d, exist_ok=True)
    return d


def _key_from_arcname(arc):
    parts = [p for p in arc.split("/") if p]
    return (parts[-2], parts[-1]) if len(parts) >= 2 else None


def _zip_members(store, file_id, work_dir):
    p = os.path.join(_tmp_dir(work_dir), f"{file_id}.zip")
    store.download(file_id, p)
    try:
        with zipfile.ZipFile(p) as z:
            return [(i.filename, i.file_size) for i in z.infolist() if not i.is_dir()]
    finally:
        os.remove(p)


def build_index(store, folder_ids, extra_zip_ids=(), work_dir=".", list_unindexed_zips=False):
    idx = {}
    for folder in folder_ids:
        listing = store.list_folder(folder)
        zips = {f["name"]: f["id"] for f in listing if (f["name"] or "").endswith(".zip")}
        covered = set()
        for f in listing:
            if not (f["name"] or "").endswith("-index.json"):
                continue
            p = os.path.join(_tmp_dir(work_dir), f["id"] + ".json")
            store.download(f["id"], p)
            try:
                data = json.load(open(p))
            except ValueError:
                data = {}
            finally:
                os.remove(p)
            for zn, entries in (data.items() if isinstance(data, dict) else []):
                if zn not in zips or not isinstance(entries, list):
                    continue
                covered.add(zn)
                for e in entries:
                    if isinstance(e, dict) and e.get("handle") and e.get("file"):
                        idx[(e["handle"], e["file"])] = {"drive_file_id": zips[zn], "archive": zn}
        if list_unindexed_zips:
            for zn, zid in zips.items():
                if zn not in covered:
                    extra_zip_ids = list(extra_zip_ids) + [zid]
    for zid in extra_zip_ids:
        name = store.get(zid)["name"]
        for arc, _size in _zip_members(store, zid, work_dir):
            k = _key_from_arcname(arc)
            if k:
                idx.setdefault(k, {"drive_file_id": zid, "archive": name})
    return idx


def annotate(recs, idx, complete=False):
    """Attach Drive locations. With a complete index, a saved record that no
    archive holds becomes ``missing``/``unarchived`` (retryable)."""
    for r in recs:
        loc = idx.get((r.get("handle"), r.get("file")))
        if loc:
            r["drive_file_id"], r["archive"] = loc["drive_file_id"], loc["archive"]
        elif complete and r.get("status") == "saved" and not r.get("drive_file_id"):
            r["status"], r["missing_reason"] = "missing", "unarchived"
    return recs


def zip_filelist(path):
    """Every entry of a local zip: name, size, CRC32 and sha256 (None for directories).

    Directories are counted separately, so a directory entry is never
    mistaken for a zero-byte file.
    """
    entries = []
    with zipfile.ZipFile(path) as z:
        for i in z.infolist():
            d = i.is_dir()
            entries.append({"name": i.filename, "size": i.file_size, "crc32": i.CRC,
                            "sha256": None if d else hashlib.sha256(z.read(i)).hexdigest()})
    files = [e for e in entries if e["sha256"] is not None]
    ext = collections.Counter(e["name"].rsplit(".", 1)[-1].lower() if "." in e["name"].split("/")[-1] else ""
                              for e in files)
    top = collections.Counter(e["name"].split("/")[0] for e in entries)
    return {"entries": entries,
            "summary": {"entries": len(entries), "dirs": len(entries) - len(files), "files": len(files),
                        "zero_byte_files": sum(1 for e in files if e["size"] == 0),
                        "by_extension": dict(ext.most_common()), "top_level": dict(top.most_common(10))}}


def spot_check(store, zip_id, recs, sample=50, seed=None, work_dir="."):
    p = os.path.join(_tmp_dir(work_dir), f"spot-{zip_id}.zip")
    store.download(zip_id, p)
    rep = {"zip_id": zip_id, "checked": 0, "matched": 0, "mismatched": [], "absent": [],
           "zero_byte_entries": 0}
    try:
        with zipfile.ZipFile(p) as z:
            members = {}
            for i in z.infolist():
                k = _key_from_arcname(i.filename)
                if k and not i.is_dir():
                    members[k] = i
                    rep["zero_byte_entries"] += i.file_size == 0
            rep["zip_entries"] = len(members)
            cands = [r for r in recs if r.get("status") == "saved"]
            rng = random.Random(seed)
            for r in rng.sample(cands, min(sample, len(cands))):
                rep["checked"] += 1
                info = members.get((r["handle"], r["file"]))
                if info is None:
                    rep["absent"].append({"handle": r["handle"], "media_id": r["media_id"]})
                    continue
                got = hashlib.sha256(z.read(info)).hexdigest()
                if got == r.get("sha256"):
                    rep["matched"] += 1
                else:
                    rep["mismatched"].append({"handle": r["handle"], "media_id": r["media_id"],
                                              "zip_sha256": got, "manifest_sha256": r.get("sha256")})
    finally:
        os.remove(p)
    rep["ok"] = not rep["mismatched"] and not rep["absent"]
    rep["archive_sha256_note"] = "per-photo hashes compared; whole-zip sha not re-derived here"
    return rep


