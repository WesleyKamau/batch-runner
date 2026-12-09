"""Attempt history: what happened the last time each account was tried.

The attempt log uses the vocabulary of the collectors
(post-manifest.jsonl): ``complete``, ``empty-on-mirror``, ``mirror-error``,
``stale-page``, ``image-fetch-failed`` plus ``cooldown`` and ``image-missing``
from the new collectors. ``saved`` rows are photos, not attempts.

None of these is ever a verdict on the account. A refusal, wall, 403, 429,
5xx or timeout means the route is cooling down; an empty fetch means the
route showed nothing, not that the account is empty.
"""
import re

ATTEMPT_STATES = ("complete", "empty-on-mirror", "mirror-error", "stale-page", "cooldown", "gone")

_COOLDOWN_HTTP = {401, 403, 408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}
_COOLDOWN_WORDS = ("login", "challenge", "timed out", "timeout", "temporarily", "connection reset",
                   "remote end closed", "rate", "blocked")


def is_cooldown_error(err):
    if not err:
        return False
    m = re.search(r"http-(\d{3})", err)
    if m:
        return int(m.group(1)) in _COOLDOWN_HTTP
    low = err.lower()
    return any(w in low for w in _COOLDOWN_WORDS)


def reason_for(rec):
    """Map one attempt record to a queue reason (None when it completed)."""
    state = rec.get("state")
    if state == "complete":
        return None
    if state == "gone":
        return "nonexistent"
    if state in ("cooldown", "stale-page"):
        return "cooldown"
    if state == "mirror-error":
        if rec.get("error") == "http-404":
            return "nonexistent"
        return "cooldown" if is_cooldown_error(rec.get("error")) else "error"
    if state == "empty-on-mirror":
        prof = rec.get("profile") or {}
        if prof.get("is_private") is True:
            return "private"
        if prof.get("found") and prof.get("is_private") is False and prof.get("posts_count") == 0:
            return "no-posts"
        if (rec.get("images_saved") or 0) > 0 and not rec.get("post_images"):
            return "pfp-only"
        return "empty-fetch"
    return "error"


def rows_from_status(status):
    """Synthetic attempt rows from a coordination status file's done lists.

    The source-A/source-B status JSONs list handles each agent finished
    (``jarvisDoneHandles``, ``instinctDoneHandles``) without per-account
    detail. They count as an older ``complete`` attempt: any real logged
    attempt placed after them wins.
    """
    agent = status.get("agent") or "agent"
    rows = []
    for key, val in status.items():
        if key.endswith("DoneHandles") and isinstance(val, list):
            rows += [{"username": h, "state": "complete", "reported_by": f"{agent}-status", "ts": 0}
                     for h in val if isinstance(h, str)]
    return rows


def latest_by_handle(rows):
    """Last attempt row per handle (file order, ``ts`` breaks nothing)."""
    latest = {}
    for r in rows:
        h = r.get("username") or r.get("handle")
        if h and r.get("state") in ATTEMPT_STATES:
            latest[h.lower()] = r
    return latest


def attempt_counts(rows):
    counts = {}
    for r in rows:
        h = r.get("username") or r.get("handle")
        if h and r.get("state") in ATTEMPT_STATES:
            counts[h.lower()] = counts.get(h.lower(), 0) + 1
    return counts

