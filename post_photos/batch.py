"""Batch uploader: local photos -> verified zip batches on Drive -> manifest.

Each batch is a small state machine persisted in state/batches/<name>.json,
so any interruption resumes at the stage it reached:

  built            zips + index.json + sha256sums.txt written to outbox/, sha256s recorded
  uploaded         every artifact on Drive (same-name strays moved to quarantine first)
  verified         Drive listing shows each artifact once with the right size AND a
                   round-trip re-download hashes to the recorded sha256 (zips also
                   pass a CRC test and contain every indexed photo)
  manifest-updated merged manifest + status file updated in place on Drive (their
                   previous versions copied to quarantine first), ledger updated
  done             local photos and zips of the batch deleted to keep disk stable

A failed verification stops the batch at ``verify-failed``; nothing downstream
happens and no local photo is deleted. Re-running moves the bad copy to
quarantine and uploads again. Nothing on Drive is ever deleted.
"""
import datetime
import json
import os
import re
import time
import zipfile

from . import drive, jsonio, merge, records

STAGES = ("built", "uploaded", "verified", "manifest-updated", "done")


def _state_path(cfg, name):
    return os.path.join(cfg.batches_dir, name + ".json")


def _save(cfg, st):
    jsonio.write_json_atomic(_state_path(cfg, st["name"]), st)


def all_states(cfg):
    out = []
    for f in sorted(os.listdir(cfg.batches_dir)):
        if f.endswith(".json"):
            out.append(jsonio.read_json(os.path.join(cfg.batches_dir, f)))
    return out


def ledger(cfg):
    return {tuple(x) for x in jsonio.read_json(cfg.ledger_path, [])}


def next_batch_name(cfg, store):
    pat = re.compile(re.escape(cfg.batch_prefix) + r"-\d{8}-batch(\d{3,})")
    nums = [0]
    for st in all_states(cfg):
        m = pat.match(st["name"])
        if m:
            nums.append(int(m.group(1)))
    if cfg.batch_folder_id:
        for f in store.list_folder(cfg.batch_folder_id):
            m = pat.match(f["name"] or "")
            if m:
                nums.append(int(m.group(1)))
    day = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
    return f"{cfg.batch_prefix}-{day}-batch{max(nums) + 1:03d}"


def _pending_entries(cfg):
    done = ledger(cfg)
    in_flight = set()
    for st in all_states(cfg):
        if st["stage"] not in ("done", "abandoned"):
            in_flight |= {(e["handle"], e["file"]) for e in st["entries"]}
    seen, out = set(), []
    for r in jsonio.read_jsonl(cfg.attempts_path):
        if r.get("state") != "saved":
            continue
        key = (r["username"], r["file"])
        path = os.path.join(cfg.photos_dir, *key)
        if key in done or key in in_flight or key in seen or not os.path.exists(path):
            continue
        seen.add(key)
        out.append({"handle": key[0], "file": key[1], "media_id": r.get("media_id") or records.media_id_from_file(key[1]),
                    "kind": r.get("kind", "post_media"), "width": r.get("width"), "height": r.get("height"),
                    "bytes": r.get("bytes"), "sha256": r.get("sha256"), "via": r.get("via")})
    return out


def build(cfg, store):
    entries = _pending_entries(cfg)
    if not entries:
        return None
    name = next_batch_name(cfg, store)
    zips, cur, cur_size, part = {}, None, 0, 0

    def open_part():
        nonlocal part
        part += 1
        zn = f"{name}-part{part:02d}.zip"
        zips[zn] = []
        return zn

    cur = open_part()
    for e in entries:
        size = os.path.getsize(os.path.join(cfg.photos_dir, e["handle"], e["file"]))
        if cur_size and cur_size + size > cfg.batch_part_bytes:
            cur, cur_size = open_part(), 0
        zips[cur].append(e)
        e["zip"] = cur
        cur_size += size
    artifacts = []
    for zn, members in zips.items():
        p = os.path.join(cfg.outbox_dir, zn)
        with zipfile.ZipFile(p + ".part", "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            for e in members:
                z.write(os.path.join(cfg.photos_dir, e["handle"], e["file"]), f"{e['handle']}/{e['file']}")
        os.replace(p + ".part", p)
        artifacts.append({"name": zn, "kind": "zip"})
    idx_name = f"{name}-index.json"
    with open(os.path.join(cfg.outbox_dir, idx_name), "w") as f:
        json.dump({zn: [{k: e[k] for k in ("handle", "file", "media_id", "bytes", "sha256", "width", "height")}
                        for e in m] for zn, m in zips.items()}, f, indent=1)
    artifacts.append({"name": idx_name, "kind": "index"})
    for a in artifacts:
        p = os.path.join(cfg.outbox_dir, a["name"])
        a.update(sha256=jsonio.sha256_file(p), size=os.path.getsize(p), md5=jsonio.md5_file(p))
    sums_name = f"{name}-sha256sums.txt"
    with open(os.path.join(cfg.outbox_dir, sums_name), "w") as f:
        for a in artifacts:
            f.write(f"{a['sha256']}  {a['name']}\n")
    p = os.path.join(cfg.outbox_dir, sums_name)
    artifacts.append({"name": sums_name, "kind": "sums", "sha256": jsonio.sha256_file(p),
                      "size": os.path.getsize(p), "md5": jsonio.md5_file(p)})
    st = {"name": name, "stage": "built", "created_at": time.time(), "artifacts": artifacts,
          "entries": entries, "history": [["built", time.time()]]}
    _save(cfg, st)
    return st


def _quarantine(cfg, store, file_id, why, st):
    store.move(file_id, cfg.quarantine_folder_id)
    st.setdefault("quarantined", []).append({"drive_file_id": file_id, "why": why, "at": time.time()})


def upload(cfg, store, st):
    listing = None
    for a in st["artifacts"]:
        if a.get("drive_file_id") and not a.get("needs_reupload"):
            continue
        local = os.path.join(cfg.outbox_dir, a["name"])
        if a.get("needs_reupload") and a.get("drive_file_id"):
            _quarantine(cfg, store, a.pop("drive_file_id"), "failed round-trip verification", st)
            _save(cfg, st)
        if listing is None:
            listing = store.list_folder(cfg.batch_folder_id)
        same = [f for f in listing if f["name"] == a["name"]]
        if not os.path.exists(local):
            st["stage"] = "abandoned"
            st["abandon_reason"] = f"local {a['name']} missing before upload; photos will be re-batched"
            _save(cfg, st)
            return False
        adopted = None
        for f in same:
            if not adopted and f.get("size") == a["size"] and f.get("md5") == a["md5"]:
                adopted = f["id"]  # resumed after an upload that finished but wasn't recorded
            else:
                _quarantine(cfg, store, f["id"], f"same-name file in batch folder ({a['name']})", st)
        a["drive_file_id"] = adopted or store.upload(local, cfg.batch_folder_id, a["name"])
        a.pop("needs_reupload", None)
        a["verified_roundtrip"] = False
        listing = None
        _save(cfg, st)
    st["stage"] = "uploaded"
    st["history"].append(["uploaded", time.time()])
    _save(cfg, st)
    return True


def verify(cfg, store, st, persist=True):
    """Listing check + round-trip re-download sha256 for every artifact.

    ``persist=False`` re-checks a finished batch without touching its state.
    """
    if not persist:
        st = json.loads(json.dumps(st))
    listing = store.list_folder(cfg.batch_folder_id)
    tmp_dir = os.path.join(cfg.work_dir, "verify-tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    zip_members = {}
    for zn in [a["name"] for a in st["artifacts"] if a["kind"] == "zip"]:
        zip_members[zn] = {f"{e['handle']}/{e['file']}" for e in st["entries"] if e.get("zip") == zn}
    ok = True
    for a in st["artifacts"]:
        problems = []
        same = [f for f in listing if f["name"] == a["name"]]
        if len(same) != 1 or same[0]["id"] != a.get("drive_file_id"):
            problems.append(f"listing shows {len(same)} file(s) named {a['name']}")
        elif same[0].get("size") is not None and same[0]["size"] != a["size"]:
            problems.append(f"size {same[0]['size']} != {a['size']}")
        if not problems:
            p = os.path.join(tmp_dir, a["name"])
            try:
                store.download(a["drive_file_id"], p)
                got = jsonio.sha256_file(p)
                if got != a["sha256"]:
                    problems.append(f"round-trip sha256 {got[:12]} != {a['sha256'][:12]}")
                elif a["kind"] == "zip":
                    with zipfile.ZipFile(p) as z:
                        if z.testzip() is not None:
                            problems.append("zip CRC failure")
                        missing = zip_members[a["name"]] - set(z.namelist())
                        if missing:
                            problems.append(f"{len(missing)} indexed photos absent from zip")
            except (OSError, zipfile.BadZipFile) as e:
                problems.append(f"download/open failed: {e}")
            finally:
                if os.path.exists(p):
                    os.remove(p)
        a["verified_roundtrip"] = not problems
        if problems:
            ok = False
            a["needs_reupload"] = True
            a["verify_problems"] = problems
        else:
            a.pop("verify_problems", None)
    if not persist:
        return ok, [{"name": a["name"], "ok": a["verified_roundtrip"], "problems": a.get("verify_problems", [])}
                    for a in st["artifacts"]]
    st["stage"] = "verified" if ok else "verify-failed"
    st["history"].append([st["stage"], time.time()])
    _save(cfg, st)
    return ok


def _replace_on_drive(cfg, store, file_id, local_path, tag, st):
    """Copy the current Drive version to quarantine, update in place, round-trip check."""
    meta = store.get(file_id)
    stem, dot, ext = meta["name"].partition(".")
    store.copy(file_id, cfg.quarantine_folder_id, f"{stem}-superseded-{tag}{dot}{ext}")
    store.update(file_id, local_path)
    check = local_path + ".roundtrip"
    store.download(file_id, check)
    same = jsonio.sha256_file(check) == jsonio.sha256_file(local_path)
    os.remove(check)
    if not same:
        raise RuntimeError(f"round-trip mismatch after updating {meta['name']}")
    st.setdefault("replaced_on_drive", []).append({"drive_file_id": file_id, "name": meta["name"]})


def update_manifest(cfg, store, st):
    zip_ids = {a["name"]: a["drive_file_id"] for a in st["artifacts"] if a["kind"] == "zip"}
    current = os.path.join(cfg.state_dir, "manifest-drive-current.jsonl.gz")
    if cfg.manifest_file_id:
        store.download(cfg.manifest_file_id, current)
    elif os.path.exists(cfg.manifest_path):
        current = cfg.manifest_path
    existing = merge.load_source(current) if os.path.exists(current) else []
    new = [records.normalize({**e, "source": f"collector:{e.get('via') or 'unknown'}",
                              "drive_file_id": zip_ids[e["zip"]], "archive": e["zip"]})
           for e in st["entries"]]
    res = merge.merge_records(existing + new)
    jsonio.write_jsonl_atomic(cfg.manifest_path, res.records)
    jsonio.write_jsonl_atomic(os.path.join(cfg.state_dir, f"superseded-{st['name']}.jsonl"),
                              [{"reason": s["reason"], "kept": list(s["kept"]), "record": s["record"]}
                               for s in res.superseded])
    if cfg.manifest_file_id:
        _replace_on_drive(cfg, store, cfg.manifest_file_id, cfg.manifest_path, st["name"], st)
    if cfg.status_file_id:
        sp = os.path.join(cfg.state_dir, "status-drive-current.json")
        status = drive.download_json(store, cfg.status_file_id, sp, {})
        done = [s for s in all_states(cfg) if s["stage"] == "done"]
        status["collector"] = {
            "updatedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "last_batch": st["name"], "batches_done": len(done) + 1,
            "photos_uploaded": sum(len(s["entries"]) for s in done) + len(st["entries"]),
            "storage": "Google Drive only (batch folder + merged manifest); MEGA is not part of this pipeline",
            "route": "anonymous signed-out routes only; no login, no accounts",
        }
        with open(sp, "w") as f:
            json.dump(status, f, indent=1)
        _replace_on_drive(cfg, store, cfg.status_file_id, sp, st["name"], st)
    led = ledger(cfg) | {(e["handle"], e["file"]) for e in st["entries"]}
    jsonio.write_json_atomic(cfg.ledger_path, sorted(list(x) for x in led))
    st["stage"] = "manifest-updated"
    st["history"].append(["manifest-updated", time.time()])
    _save(cfg, st)


def cleanup(cfg, st):
    """Delete local copies only after Drive verification + manifest update."""
    for e in st["entries"]:
        p = os.path.join(cfg.photos_dir, e["handle"], e["file"])
        if os.path.exists(p) and (not e.get("sha256") or jsonio.sha256_file(p) == e["sha256"]):
            os.remove(p)
        d = os.path.dirname(p)
        if os.path.isdir(d) and not os.listdir(d):
            os.rmdir(d)
    for a in st["artifacts"]:
        p = os.path.join(cfg.outbox_dir, a["name"])
        if os.path.exists(p):
            os.remove(p)
    st["stage"] = "done"
    st["history"].append(["done", time.time()])
    _save(cfg, st)


def advance(cfg, store, st, stop_after=None):
    while st["stage"] not in ("done", "abandoned"):
        stage = st["stage"]
        if stage in ("built", "verify-failed"):
            if stage == "verify-failed" and stop_after == "verify":
                break
            if not upload(cfg, store, st):
                break
        elif stage == "uploaded":
            if not verify(cfg, store, st):
                break
        elif stage == "verified":
            update_manifest(cfg, store, st)
        elif stage == "manifest-updated":
            cleanup(cfg, st)
        if stop_after and st["stage"].startswith(stop_after):
            break
    return {"name": st["name"], "stage": st["stage"]}


def run(cfg, store, stop_after=None):
    """Advance unfinished batches; build a new one if none is unfinished."""
    store = drive.guarded(store)
    for need in ("batch_folder_id", "quarantine_folder_id"):
        if not getattr(cfg, need):
            raise RuntimeError(f"{need.upper()} not set (DRIVE_{need.upper()})")
    pending = [s for s in all_states(cfg) if s["stage"] not in ("done", "abandoned")]
    if not pending:
        st = build(cfg, store)
        if st is None:
            return []
        if stop_after == "build":
            return [{"name": st["name"], "stage": st["stage"]}]
        pending = [st]
    return [advance(cfg, store, st, stop_after) for st in pending]

