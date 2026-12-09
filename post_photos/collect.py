"""Collector loop: walk the retry queue through the anonymous routes.

Guarantees:
- Never downloads a photo twice: media ids saved in the merged manifest
  (``guard_ids``) or already saved in this WORK_DIR are skipped. Missing
  records (placeholders, 0-byte, failed fetches) are not in the guard, so
  they are retried.
- A wall/redirect/401/403/429/5xx/timeout is logged as ``cooldown``. After
  COLLECT_MAX_CONSECUTIVE_COOLDOWNS in a row the route rests for
  COOLDOWN_SECONDS (persisted, so a resumed run honors it). HTTP refusals are
  never retried inside a run.
- Every event is appended (fsync) to state/attempts.jsonl before moving on,
  so a crash loses at most the image in flight.
- Stops cleanly on the time budget or when unbatched local bytes reach
  COLLECT_MAX_LOCAL_BYTES (run ``batch`` to upload and free the disk).
- Soft throttling: a mirror under load often answers 200 with an empty
  page instead of refusing. After COLLECT_MAX_CONSECUTIVE_EMPTIES empty
  results in a row on one route, the route rests for
  COLLECT_EMPTY_COOLDOWN_SECONDS and every handle in that streak gets a
  ``cooldown`` record (error ``empty-streak``), so ``pending`` re-queues it
  later instead of treating the empty fetch as an answer.
- Prints one progress line per account (COLLECT_PROGRESS=0 turns it off).
"""
import hashlib
import os
import time

from . import attempts, jsonio, records, routes as routes_mod


def _dir_bytes(path):
    total = 0
    for dp, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(dp, f))
            except OSError:
                pass
    return total


def local_saved_media_ids(cfg):
    return {r.get("media_id") or records.media_id_from_file(r.get("file"))
            for r in jsonio.read_jsonl(cfg.attempts_path) if r.get("state") == "saved"} - {None}


def pending(queue, attempt_rows, cooldown_seconds=3600, empty_retry_seconds=7200, max_empty_attempts=2):
    """Queue entries still worth trying, given this WORK_DIR's attempt log.

    Never tried -> as is. Last attempt a cooldown/stale page -> retried after
    ``cooldown_seconds``. Empty fetch -> retried after ``empty_retry_seconds``
    until ``max_empty_attempts`` empties; an empty fetch is never final on its
    first occurrence. Complete or a hard route error (e.g. 404) -> dropped.
    """
    latest = attempts.latest_by_handle(attempt_rows)
    empties = {}
    for r in attempt_rows:
        h = (r.get("username") or r.get("handle") or "").lower()
        if r.get("state") == "empty-on-mirror":
            empties[h] = empties.get(h, 0) + 1
    out = []
    for e in queue:
        key = e["handle"].lower()
        last = latest.get(key)
        if last is None:
            out.append(e)
        elif last.get("state") in ("cooldown", "stale-page"):
            out.append({**e, "not_before": float(last.get("ts") or 0) + cooldown_seconds})
        elif last.get("state") == "empty-on-mirror" and empties.get(key, 0) < max_empty_attempts:
            out.append({**e, "not_before": float(last.get("ts") or 0) + empty_retry_seconds})
    return out


def run(cfg, queue, guard_ids, http=None, route_names=None, now=time.time, sleep=time.sleep,
        max_seconds=None, progress=None, canaries=()):
    http = http or routes_mod.urllib_http
    route_names = route_names or cfg.routes
    state = jsonio.read_json(cfg.collect_state_path, {}) or {}
    state.setdefault("routes", {})
    rts = {n: routes_mod.make(n, http, cfg.max_post_images) for n in route_names}
    local_ids = local_saved_media_ids(cfg)
    local_bytes = _dir_bytes(cfg.photos_dir)
    started = now()
    consecutive = {n: 0 for n in route_names}
    empties = {n: [] for n in route_names}  # handles in the current empty streak, per route
    cooled_this_run = False
    stats = {"handles_attempted": 0, "images_saved": 0, "complete": 0, "empty": 0, "soft_cooldowns": 0}
    if progress is None:
        progress = (lambda line: print(line, flush=True)) if cfg.progress else (lambda line: None)
    last = {}

    def emit(rec):
        rec["ts"] = round(now(), 1)
        jsonio.append_jsonl(cfg.attempts_path, rec)
        if rec.get("state") in attempts.ATTEMPT_STATES:
            last[rec["username"]] = rec

    def rest_route(rname, until, error):
        nonlocal cooled_this_run
        state["routes"][rname] = {"cooldown_until": until, "last_error": error}
        cooled_this_run = True
        save_state()

    def route_healthy(rname):
        """A handle known to have posts still lists fine: the empties were real, not throttling."""
        for c in canaries:
            lst = rts[rname].listing(c)
            sleep(cfg.page_sleep)
            if lst.state == "ok":
                return True
            if lst.state == "cooldown":
                return False
        return False

    def note_empty(rname, h, base):
        empties[rname].append(h)
        if len(empties[rname]) >= cfg.max_consecutive_empties:
            if canaries and route_healthy(rname):
                stats["canary_passes"] = stats.get("canary_passes", 0) + 1
                empties[rname] = []
                return
            for sh in empties[rname]:  # re-queue the whole streak; an empty page is not an answer
                emit({**base, "username": sh, "state": "cooldown", "error": "empty-streak", "downloaded": False})
            empties[rname] = []
            stats["soft_cooldowns"] += 1
            rest_route(rname, now() + cfg.empty_cooldown_seconds, "empty-streak")

    def save_state():
        state["updated_at"] = round(now(), 1)
        jsonio.write_json_atomic(cfg.collect_state_path, state)

    def available():
        t = now()
        return [n for n in route_names if state["routes"].get(n, {}).get("cooldown_until", 0) <= t]

    def finish(reason):
        save_state()
        return {"stop_reason": reason, **stats, "local_bytes": local_bytes}

    total = len(queue)
    for pos, entry in enumerate(queue, 1):
        h = entry["handle"]
        if entry.get("not_before") and entry["not_before"] > now():
            continue
        if max_seconds and now() - started > max_seconds:
            return finish("time-budget")
        if local_bytes >= cfg.max_local_bytes:
            return finish("local-budget")
        if not available() and cfg.wait_through_cooldown:
            wake = min(state["routes"].get(n, {}).get("cooldown_until", 0) for n in route_names)
            wait = wake - now() + 1
            if max_seconds and now() - started + wait > max_seconds:
                return finish("route-cooldown" if cooled_this_run else "all-routes-cooling-down")
            stats["waited_seconds"] = stats.get("waited_seconds", 0) + max(0, round(wait))
            sleep(max(0, wait))
        if not available():
            return finish("route-cooldown" if cooled_this_run else "all-routes-cooling-down")
        stats["handles_attempted"] += 1
        saved_before = stats["images_saved"]
        for rname in available():
            route = rts[rname]
            lst = route.listing(h)
            base = {"username": h, "via": route.name, "route": rname}
            if lst.state == "cooldown":
                emit({**base, "state": "cooldown", "error": lst.error, "downloaded": False})
                consecutive[rname] += 1
                if consecutive[rname] >= cfg.max_consecutive_cooldowns:
                    rest_route(rname, now() + cfg.cooldown_seconds, lst.error)
                sleep(cfg.page_sleep)
                continue
            consecutive[rname] = 0
            if lst.state == "gone":
                emit({**base, "state": "gone", "error": lst.error, "downloaded": False})
                stats["gone"] = stats.get("gone", 0) + 1
                sleep(cfg.page_sleep)
                break
            if lst.state == "error":
                emit({**base, "state": "mirror-error", "error": lst.error, "downloaded": False})
                sleep(cfg.page_sleep)
                continue
            got_posts = got_any = img403 = 0
            for img in lst.images:
                if max_seconds and now() - started > max_seconds:
                    return finish("time-budget")
                mid = img.media_id
                dest = os.path.join(cfg.photos_dir, h, img.file)
                if (mid and (mid in guard_ids or mid in local_ids)) or os.path.exists(dest):
                    got_any += 1
                    got_posts += img.kind == "post_media"
                    continue
                resp, failed = routes_mod._call(http, "GET", img.url, timeout=20)
                status, data = resp if resp else (None, b"")
                if failed or status != 200:
                    err = failed.error if failed else f"http-{status}"
                    img403 += status == 403
                    emit({**base, "state": "image-fetch-failed", "file": img.file, "media_id": mid,
                          "kind": img.kind, "error": err, "downloaded": False})
                    continue
                if not records.is_image(data):
                    continue  # video or an HTML error page: not a photo
                if len(data) < records.PLACEHOLDER_MAX_BYTES:
                    emit({**base, "state": "image-missing", "file": img.file, "media_id": mid,
                          "kind": img.kind, "missing_reason": "placeholder", "bytes": len(data),
                          "downloaded": False})
                    continue
                w, hh = records.image_size(data)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest + ".part", "wb") as f:
                    f.write(data)
                os.replace(dest + ".part", dest)
                local_bytes += len(data)
                if mid:
                    local_ids.add(mid)
                emit({**base, "state": "saved", "kind": img.kind, "file": img.file, "media_id": mid,
                      "post": img.post, "sourceUrl": img.url, "width": w, "height": hh,
                      "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "downloaded": True})
                stats["images_saved"] += 1
                got_any += 1
                got_posts += img.kind == "post_media"
                sleep(cfg.image_sleep)
            summary = {"images_saved": got_any, "post_images": got_posts}
            if lst.profile is not None:
                summary["profile"] = lst.profile
            if got_posts == 0 and img403 and not got_any:
                emit({**base, "state": "stale-page", "failed_urls": img403, "downloaded": False})
                sleep(cfg.page_sleep)
                continue
            if got_posts == 0:
                emit({**base, "state": "empty-on-mirror", "downloaded": got_any > 0, **summary})
                stats["empty"] += 1
                prof = lst.profile or {}
                if prof.get("is_private") is True or prof.get("posts_count") == 0:
                    stats["labeled_terminal"] = stats.get("labeled_terminal", 0) + 1  # definitive, not throttling
                else:
                    note_empty(rname, h, base)
                sleep(cfg.page_sleep)
                continue
            emit({**base, "state": "complete", "downloaded": True, **summary})
            empties[rname] = []
            stats["complete"] += 1
            sleep(cfg.page_sleep)
            break
        rec = last.get(h, {})
        streak = max((len(v) for v in empties.values()), default=0)
        progress(f"[{pos}/{total}] {h} {rec.get('state', 'skipped')} imgs={stats['images_saved'] - saved_before} "
                 f"posts={rec.get('post_images', 0)} saved_total={stats['images_saved']} "
                 f"complete={stats['complete']} empty_streak={streak}"
                 + (f" err={rec['error']}" if rec.get("error") else ""))
    return finish("queue-finished")

