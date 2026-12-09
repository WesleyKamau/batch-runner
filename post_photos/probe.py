"""Aggregate-only route probe: how each listing route answers at a given pace."""
import collections
import json
import os
import sys
import time

from . import config, jsonio, routes


def main():
    cfg = config.load()
    n = int(os.environ.get("PROBE_N", "30"))
    gap = float(os.environ.get("PROBE_GAP", "3"))
    names = os.environ.get("PROBE_ROUTES", "sn,mirror").split(",")
    skip = int(os.environ.get("PROBE_SKIP", "0"))
    q = list(jsonio.iter_jsonl(cfg.queue_path))
    print(json.dumps({"queue": len(q)}), flush=True)
    hs = [e["handle"] for e in q][skip:skip + n]
    rts = {r: routes.make(r, routes.urllib_http, 12) for r in names}
    tally = {r: collections.Counter() for r in names}
    seq = {r: [] for r in names}
    t0 = time.time()
    for i, h in enumerate(hs):
        for r in names:
            lst = rts[r].listing(h)
            key = lst.state + (":" + lst.error if lst.error else "")
            tally[r][key] += 1
            seq[r].append({"ok": "o", "empty": "e", "cooldown": "C", "error": "x"}[lst.state])
            time.sleep(gap)
    print(json.dumps({"n": len(hs), "gap": gap, "secs": round(time.time() - t0),
                      "tally": {r: dict(c) for r, c in tally.items()},
                      "seq": {r: "".join(s) for r, s in seq.items()}}), flush=True)


if __name__ == "__main__":
    main()
