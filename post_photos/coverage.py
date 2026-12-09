"""Coverage report and retry queue, driven by the merged manifest.

The manifest decides what exists and who holds it; the roster decides who
should; the attempt history only explains why an account is still short.
Ownership is never inferred from handle ranges or zip contents.
"""
import collections
from dataclasses import dataclass, field

from . import attempts, records

# Every account below target gets exactly one reason, picked in this order.
REASONS = (
    "placeholder",     # holds dead-image / 0-byte / failed / unarchived records to refetch
    "provisional-only",  # would reach target only with provisional 640 px copies; needs full-res
    "not-attempted",   # no attempt on record
    "cooldown",        # last attempt hit a wall/403/429/5xx/timeout: retry later
    "private",         # route reported the profile private (rechecked, never final)
    "no-posts",        # route reported zero public posts (rechecked, never final)
    "pfp-only",        # only a profile picture came back
    "empty-fetch",     # route returned nothing; NOT proof of an empty account
    "error",           # other route error (parse failure, ...)
    "nonexistent",     # route says the profile does not exist (terminal)
    "unreachable",     # empty/pfp-only/error on 3+ attempts (terminal)
    "needs-more",      # last attempt completed but too few usable photos came back
)
# Terminal reasons are labeled once and never queued again.
TERMINAL = ("private", "no-posts", "nonexistent", "unreachable")
# Lower = sooner in the queue (after followers-first).
_QUEUE_ORDER = {r: i for i, r in enumerate(
    ("placeholder", "not-attempted", "provisional-only", "needs-more", "error", "empty-fetch",
     "pfp-only", "cooldown", "private", "no-posts", "nonexistent", "unreachable"))}


@dataclass
class Coverage:
    accounts: list
    buckets: dict
    extra_handles: list = field(default_factory=list)
    full_res_only: bool = True
    target: int = 2


def compute(roster, manifest, history, target=2, full_res_only=True):
    by_handle = collections.defaultdict(list)
    for r in manifest:
        if r.get("handle"):
            by_handle[r["handle"].lower()].append(r)
    latest = attempts.latest_by_handle(history)
    tries = attempts.attempt_counts(history)
    roster_lower = set()
    accounts = []
    buckets = {"2+": [], "1": [], "0": []}
    for row in roster:
        handle = row["handle"]
        key = handle.lower()
        roster_lower.add(key)
        recs = by_handle.get(key, [])
        full = [r for r in recs if records.is_usable(r, full_res_only=True)]
        anyres = [r for r in recs if records.is_usable(r, full_res_only=False)]
        usable = full if full_res_only else anyres
        missing = sorted({r["media_id"] for r in recs if r.get("status") == "missing"}
                         - {r["media_id"] for r in recs if r.get("status") == "saved"})
        n = len(usable)
        last = latest.get(key)
        reason = None
        if n < target:
            if missing:
                reason = "placeholder"
            elif full_res_only and len(anyres) >= target:
                reason = "provisional-only"
            elif last is None:
                reason = "not-attempted" if not recs else "needs-more"
            else:
                reason = attempts.reason_for(last) or "needs-more"
                if reason in ("pfp-only", "empty-fetch", "error") and tries.get(key, 0) >= 3:
                    reason = "unreachable"
        member = row.get("exportMembership") or {}
        accounts.append({
            "handle": handle, "usable": n, "usable_full": len(full), "usable_any_res": len(anyres),
            "missing_media_ids": missing, "reason": reason, "follower": bool(member.get("follower")),
            "attempts": tries.get(key, 0), "last_state": (last or {}).get("state"),
            "last_error": (last or {}).get("error"), "last_ts": (last or {}).get("ts"),
            "sources": sorted({r.get("source") for r in recs if r.get("status") == "saved"}),
        })
        buckets["2+" if n >= target else str(min(n, 1))].append(handle)
    extra = sorted(h for h in by_handle if h not in roster_lower)
    return Coverage(accounts, buckets, extra, full_res_only, target)


def retry_queue(cov, now, cooldown_seconds=3600):
    q = []
    for a in cov.accounts:
        if a["reason"] is None or a["reason"] in TERMINAL:
            continue
        e = {"handle": a["handle"], "reason": a["reason"], "usable": a["usable"],
             "needed": max(0, cov.target - a["usable"]), "missing_media_ids": a["missing_media_ids"],
             "follower": a["follower"], "attempts": a["attempts"]}
        if a["reason"] == "cooldown" and a.get("last_ts"):
            e["not_before"] = float(a["last_ts"]) + cooldown_seconds
        q.append(e)
    q.sort(key=lambda e: (not e["follower"], _QUEUE_ORDER[e["reason"]], e["usable"], e["attempts"],
                          e["handle"].lower()))
    return q


def status_of(a):
    if a["reason"] is None:
        return "collected"
    return a["reason"] if a["reason"] in TERMINAL else "pending"


def status_counts(cov):
    return dict(collections.Counter(status_of(a) for a in cov.accounts).most_common())


def summary(cov):
    reasons = collections.Counter(a["reason"] for a in cov.accounts if a["reason"])
    return {"roster": len(cov.accounts), "target": cov.target, "full_res_only": cov.full_res_only,
            "accounts_2plus": len(cov.buckets["2+"]), "accounts_1": len(cov.buckets["1"]),
            "accounts_0": len(cov.buckets["0"]), "reasons": dict(reasons.most_common()),
            "reasons_by_bucket": {
                b: dict(collections.Counter(a["reason"] for a in cov.accounts
                                            if a["handle"] in set(hs)).most_common())
                for b, hs in cov.buckets.items() if b != "2+"},
            "handles_in_manifest_not_in_roster": len(cov.extra_handles)}


def render_markdown(cov, reconciliation=None):
    s = summary(cov)
    res = "full-resolution" if cov.full_res_only else "any-resolution (provisional 640 px copies counted)"
    lines = [f"# Post-photo coverage ({res}, target {cov.target})", "",
             f"Roster accounts: {s['roster']}", "",
             "| Bucket | Accounts |", "| --- | --- |",
             f"| 2+ usable | {s['accounts_2plus']} |", f"| 1 usable | {s['accounts_1']} |",
             f"| 0 usable | {s['accounts_0']} |", ""]
    for b, label in (("1", "1 usable"), ("0", "0 usable")):
        lines += [f"## {label}: reasons", "", "| Reason | Accounts |", "| --- | --- |"]
        for r, n in s["reasons_by_bucket"].get(b, {}).items():
            lines.append(f"| {r} | {n} |")
        lines.append("")
    lines += ["Reasons are never verdicts: cooldown, private, no-posts and empty-fetch stay in the",
              "retry queue. Per-account detail: coverage-accounts.jsonl.", ""]
    if reconciliation:
        lines += ["## Count reconciliation", "", "| Count | Value | Meaning |", "| --- | --- | --- |"]
        for k, (v, meaning) in reconciliation.items():
            lines.append(f"| {k} | {v} | {meaning} |")
        lines.append("")
    if cov.extra_handles:
        lines += [f"Handles in the manifest but not in the roster: {len(cov.extra_handles)} "
                  "(kept, listed in coverage-summary.json).", ""]
    return "\n".join(lines)

