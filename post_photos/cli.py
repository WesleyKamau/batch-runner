"""Command line: ``PYTHONPATH=scripts/character-lab python3 -m post_photos <command>``.

Commands (all read config from the environment; see docs/collection-runbook.md):
  pull            download roster, merged manifest and attempt history from Drive
  plan            coverage report + retry queue from the merged manifest
  collect         run the anonymous collectors over the retry queue
  batch           zip, upload, verify (listing + round-trip sha256), update manifest/status
  verify-batch    re-verify a finished batch on Drive without changing anything
  merge           merge/dedupe manifest files into one manifest (+ coverage)
  index-archive   map photos to the Drive zips that hold them
  spot-check      re-hash a sample of a zip's photos against the manifest
  checkpoint      push | restore WORK_DIR state to/from Drive
  cycle           restore -> (collect -> batch -> plan) x N, checkpointing after each batch
"""
import argparse
import json
import os
import sys
import time

from . import archive, attempts as attempts_mod, batch, checkpoint, collect, config, coverage, jsonio, merge, records


def _log(*a):
    print(*a, flush=True)


def _history_rows(cfg):
    """Attempt history, oldest first: status-file done lists, then logs, then this WORK_DIR."""
    paths = list(cfg.history_paths)
    hist_dir = os.path.join(cfg.state_dir, "history")
    if os.path.isdir(hist_dir):
        paths += [os.path.join(hist_dir, f) for f in sorted(os.listdir(hist_dir))]
    status_rows, log_rows = [], []
    for p in paths:
        if p.endswith(".json"):
            status_rows += attempts_mod.rows_from_status(jsonio.read_json(p, {}) or {})
        else:
            log_rows += jsonio.read_jsonl(p)
    return status_rows + log_rows + jsonio.read_jsonl(cfg.attempts_path)


def _load_roster(cfg):
    if not os.path.exists(cfg.roster_path):
        raise SystemExit(f"roster not found at {cfg.roster_path} (set ROSTER_PATH or run `pull`)")
    return [r for r in jsonio.iter_jsonl(cfg.roster_path) if r.get("handle")]


def _load_manifest(cfg):
    if not os.path.exists(cfg.manifest_path):
        raise SystemExit(f"merged manifest not found at {cfg.manifest_path} (set MANIFEST_PATH or run `pull`)")
    return merge.load_source(cfg.manifest_path)


def planning_view(cfg):
    """Merged manifest plus photos saved locally but not yet batched."""
    manifest = _load_manifest(cfg)
    local = [records.normalize({**r, "source": f"collector:{r.get('via')}"})
             for r in jsonio.read_jsonl(cfg.attempts_path) if r.get("state") in ("saved", "image-missing")]
    return manifest, (merge.merge_records(manifest + local).records if local else manifest)


def reconciliation(manifest, history):
    by_src = {}
    for r in manifest:
        k = (r.get("source") or "?").split(":")[0]
        by_src[k] = by_src.get(k, 0) + 1
    saved = [r for r in history if r.get("state") == "saved"]
    post = sum(1 for r in saved if r.get("kind", "post_media") == "post_media")
    rec = {
        "merged manifest rows": (len(manifest), "one row per (handle, media id) post photo after dedupe; "
                                 "includes missing rows (placeholders/0-byte), excludes profile pictures"),
        "merged rows saved": (sum(r["status"] == "saved" for r in manifest), "rows that are real photos"),
        "merged rows missing": (sum(r["status"] == "missing" for r in manifest),
                                "placeholders, 0-byte, failed or unarchived: retry queue, not photos"),
        "attempt-log saved rows": (len(saved), "every `saved` event in the live/attempt logs, "
                                   "post photos AND profile pictures, before cross-archive dedupe"),
        "attempt-log saved post photos": (post, "`saved` events of kind post_media"),
        "attempt-log saved profile pictures": (len(saved) - post, "avatars; never counted as post photos"),
    }
    for k, v in sorted(by_src.items()):
        rec[f"merged rows from {k}"] = (v, "holder of the kept copy per the merged manifest")
    return rec


def cmd_pull(cfg, args):
    store = config.open_store(cfg)
    if cfg.roster_file_id:
        store.download(cfg.roster_file_id, cfg.roster_path)
        _log("roster ->", cfg.roster_path)
    if cfg.manifest_file_id:
        store.download(cfg.manifest_file_id, cfg.manifest_path)
        _log("merged manifest ->", cfg.manifest_path)
    hist = os.path.join(cfg.state_dir, "history")
    os.makedirs(hist, exist_ok=True)
    for fid in cfg.history_file_ids:
        name = store.get(fid)["name"]
        store.download(fid, os.path.join(hist, f"{fid}-{name}"))
        _log("history ->", name)


def cmd_plan(cfg, args):
    roster = _load_roster(cfg)
    manifest, view = planning_view(cfg)
    history = _history_rows(cfg)
    cov = coverage.compute(roster, view, history, cfg.target_per_account, cfg.full_res_only)
    q = coverage.retry_queue(cov, time.time(), cfg.cooldown_seconds)
    jsonio.write_jsonl_atomic(cfg.queue_path, q)
    os.makedirs(cfg.reports_dir, exist_ok=True)
    jsonio.write_jsonl_atomic(os.path.join(cfg.reports_dir, "coverage-accounts.jsonl"), cov.accounts)
    jsonio.write_jsonl_atomic(os.path.join(cfg.reports_dir, "retry-queue.jsonl"), q)
    summ = coverage.summary(cov)
    summ["handles_in_manifest_not_in_roster_list"] = cov.extra_handles
    summ["retry_queue"] = len(q)
    provisional = [r for r in view if r.get("status") == "saved" and r.get("kind") == "post_media"
                   and r.get("resolution") == "provisional"]
    jsonio.write_jsonl_atomic(os.path.join(cfg.reports_dir, "provisional-640px.jsonl"), provisional)
    summ["provisional_640_photos"] = len(provisional)
    summ["provisional_640_accounts"] = len({r["handle"] for r in provisional})
    jsonio.write_json_atomic(os.path.join(cfg.reports_dir, "coverage-summary.json"), summ)
    with open(os.path.join(cfg.reports_dir, "coverage-report.md"), "w") as f:
        f.write(coverage.render_markdown(cov, reconciliation(manifest, history)))
    labels = [{"handle": a["handle"], "status": coverage.status_of(a), "reason": a["reason"],
               "usable": a["usable"], "attempts": a["attempts"], "last_state": a["last_state"]} for a in cov.accounts]
    jsonio.write_jsonl_atomic(os.path.join(cfg.reports_dir, "account-status.jsonl"), labels)
    summ["status_counts"] = coverage.status_counts(cov)
    _log(json.dumps({k: summ[k] for k in ("roster", "accounts_2plus", "accounts_1", "accounts_0",
                                          "retry_queue", "reasons", "status_counts")}, indent=1))
    _log("status_counts " + json.dumps(summ["status_counts"]))
    return q


def cmd_collect(cfg, args):
    q = cmd_plan(cfg, args)
    if args.limit:
        q = q[: args.limit]
    man = _load_manifest(cfg)
    guard = records.saved_media_ids(man)
    seen = []
    for r in man:
        h = r.get("handle")
        if h and r.get("status") == "saved" and r.get("kind") == "post_media" and h not in seen:
            seen.append(h)
    canaries = seen[:: max(1, len(seen) // 3)][:3] if seen else []
    res = collect.run(cfg, q, guard, max_seconds=args.max_seconds, canaries=canaries)
    _log(json.dumps(res))
    return res


def cmd_batch(cfg, args):
    store = config.open_store(cfg)
    results = batch.run(cfg, store, stop_after=args.stop_after)
    for r in results:
        _log(f"{r['name']}: {r['stage']}")
        if r["stage"] == "done" and cfg.control_folder_id:
            _log("checkpoint:", checkpoint.push(cfg, store))
    if any(r["stage"] in ("verify-failed", "abandoned") for r in results):
        return 2
    return 0


def cmd_verify_batch(cfg, args):
    store = config.open_store(cfg)
    st = jsonio.read_json(os.path.join(cfg.batches_dir, args.name + ".json"))
    if not st:
        raise SystemExit(f"no batch state for {args.name}")
    ok, detail = batch.verify(cfg, store, st, persist=False)
    _log(json.dumps({"batch": args.name, "ok": ok, "artifacts": detail}, indent=1))
    return 0 if ok else 2


def cmd_merge(cfg, args):
    sources = []
    for s in args.source:
        path, _, label = s.partition("=")
        sources.append((path, label or None))
    out = args.out or cfg.manifest_path
    res = merge.merge_files(sources, out, superseded_path=out + ".superseded.jsonl")
    recs = merge.load_source(out)
    if args.archive_index:
        idx = {tuple(k.split("\t", 1)): v for k, v in jsonio.read_json(args.archive_index).items()}
        recs = archive.annotate(recs, idx, complete=args.index_complete)
        jsonio.write_jsonl_atomic(out, merge.merge_records(recs).records)
    if args.push:
        if not (cfg.manifest_file_id and cfg.quarantine_folder_id):
            raise SystemExit("--push needs DRIVE_MANIFEST_FILE_ID and DRIVE_QUARANTINE_FOLDER_ID")
        store = config.open_store(cfg)
        audit = {"name": "merge"}
        tag = "merge-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        batch._replace_on_drive(cfg, store, cfg.manifest_file_id, out, tag, audit)
        _log("pushed to Drive; previous version copied to quarantine as", tag)
    _log(json.dumps({"out": out, "rows": len(res.records), "superseded": len(res.superseded),
                     "cross_handle_media_ids": len(res.cross_handle_media_ids),
                     "shared_content_groups": res.shared_content_groups,
                     "input_counts": res.input_counts}, indent=1))


def cmd_index_archive(cfg, args):
    store = config.open_store(cfg)
    idx = archive.build_index(store, args.folder, args.zip, cfg.work_dir, args.list_unindexed_zips)
    jsonio.write_json_atomic(args.out, {f"{h}\t{f}": v for (h, f), v in idx.items()})
    _log(f"{len(idx)} photo locations -> {args.out}")


def cmd_spot_check(cfg, args):
    store = config.open_store(cfg)
    recs = [r for r in _load_manifest(cfg) if not args.source or (r.get("source") or "").startswith(args.source)]
    rep = archive.spot_check(store, args.zip, recs, args.sample, args.seed, cfg.work_dir)
    path = os.path.join(cfg.reports_dir, f"spot-check-{args.zip}.json")
    jsonio.write_json_atomic(path, rep)
    _log(json.dumps({k: rep[k] for k in ("checked", "matched", "ok", "zero_byte_entries")}), "->", path)
    return 0 if rep["ok"] else 2


def cmd_checkpoint(cfg, args):
    store = config.open_store(cfg)
    if args.action == "push":
        _log(checkpoint.push(cfg, store))
    else:
        _log(checkpoint.restore(cfg, store) or "local state is current; nothing restored")


def cmd_cycle(cfg, args):
    store = config.open_store(cfg)
    restored = checkpoint.restore(cfg, store)
    _log("restored:", restored or "nothing (local state current)")
    if not os.path.exists(cfg.manifest_path) or not os.path.exists(cfg.roster_path):
        cmd_pull(cfg, args)
    for i in range(args.rounds):
        rc = cmd_batch(cfg, args)  # finish anything left from a previous runtime first
        if rc:
            return rc
        res = cmd_collect(cfg, args)
        rc = cmd_batch(cfg, args)
        if rc:
            return rc
        if res["stop_reason"] in ("all-routes-cooling-down", "route-cooldown"):
            _log(f"round {i + 1}: routes cooling down; stop and come back after COOLDOWN_SECONDS")
            break
        if res["stop_reason"] == "queue-finished" and res["handles_attempted"] == 0:
            _log("queue empty or every entry waiting on its cooldown window")
            break
        if res.get("images_saved", 0) == 0:
            _log(f"round {i + 1}: nothing new saved; stop and retry next cycle")
            break
    cmd_plan(cfg, args)
    if cfg.control_folder_id:
        for attempt in range(3):
            try:
                _push_status(cfg, config.open_store(cfg))
                break
            except Exception as e:  # stale connection after a long run; retry on a fresh client
                _log(f"status push attempt {attempt + 1} failed: {type(e).__name__}")
                time.sleep(5)
    return 0


def _push_status(cfg, store):
    """Keep one account-status.jsonl (handle, terminal status) in the Drive control folder."""
    path = os.path.join(cfg.reports_dir, "account-status.jsonl")
    if not os.path.exists(path):
        return
    for f in store.list_folder(cfg.control_folder_id):
        if f.get("name") == "account-status.jsonl":
            store.update(f["id"], path)
            _log("account-status.jsonl updated")
            return
    store.upload(path, cfg.control_folder_id, "account-status.jsonl")
    _log("account-status.jsonl created")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="post_photos", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("pull")
    sub.add_parser("plan")
    p = sub.add_parser("collect")
    p.add_argument("--max-seconds", type=int, default=None)
    p.add_argument("--limit", type=int, default=0)
    p = sub.add_parser("batch")
    p.add_argument("--stop-after", choices=["build", "upload", "verify"], default=None)
    p = sub.add_parser("verify-batch")
    p.add_argument("name")
    p = sub.add_parser("merge")
    p.add_argument("--source", action="append", required=True, help="path[=default-source-label]")
    p.add_argument("--out")
    p.add_argument("--archive-index")
    p.add_argument("--index-complete", action="store_true")
    p.add_argument("--push", action="store_true", help="replace the Drive manifest (old version to quarantine)")
    p = sub.add_parser("index-archive")
    p.add_argument("--folder", action="append", default=[])
    p.add_argument("--zip", action="append", default=[])
    p.add_argument("--list-unindexed-zips", action="store_true")
    p.add_argument("--out", required=True)
    p = sub.add_parser("spot-check")
    p.add_argument("--zip", required=True)
    p.add_argument("--source", default="jarvis")
    p.add_argument("--sample", type=int, default=200)
    p.add_argument("--seed", type=int, default=None)
    p = sub.add_parser("checkpoint")
    p.add_argument("action", choices=["push", "restore"])
    p = sub.add_parser("cycle")
    p.add_argument("--rounds", type=int, default=1)
    p.add_argument("--max-seconds", type=int, default=1800)
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--stop-after", default=None)
    args = ap.parse_args(argv)
    cfg = config.load()
    fn = globals()["cmd_" + args.cmd.replace("-", "_")]
    rc = fn(cfg, args)
    return rc if isinstance(rc, int) else 0


if __name__ == "__main__":
    sys.exit(main())

