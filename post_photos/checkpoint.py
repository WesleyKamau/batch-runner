"""Checkpoint WORK_DIR state to Drive and restore it after a disconnect.

Each push writes a new, timestamped ``collector-checkpoint-<stamp>.zip`` to the
control folder (never overwriting an older one, so nothing is superseded).
Photos are not included: unbatched photos lost with a runtime are simply
collected again (they were never in the manifest, so no double save).
"""
import datetime
import json
import os
import re
import zipfile

from . import jsonio

PREFIX = "collector-checkpoint-"
_PAT = re.compile(re.escape(PREFIX) + r"(\d{8}-\d{4,6})\.zip$")
_SKIP = ("manifest-drive-current", "status-drive-current", ".tmp", ".part")


def _stamp():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")


def push(cfg, store, stamp=None):
    stamp = stamp or _stamp()
    name = f"{PREFIX}{stamp}.zip"
    path = os.path.join(cfg.work_dir, name)
    attempts_bytes = os.path.getsize(cfg.attempts_path) if os.path.exists(cfg.attempts_path) else 0
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for dp, _, files in os.walk(cfg.state_dir):
            for f in files:
                if any(s in f for s in _SKIP):
                    continue
                full = os.path.join(dp, f)
                z.write(full, os.path.relpath(full, cfg.state_dir))
        z.writestr("CHECKPOINT.json", json.dumps({"stamp": stamp, "attempts_bytes": attempts_bytes}))
    sha = jsonio.sha256_file(path)
    fid = store.upload(path, cfg.control_folder_id, name)
    os.remove(path)
    jsonio.write_json_atomic(os.path.join(cfg.state_dir, "last-checkpoint.json"),
                             {"stamp": stamp, "name": name, "drive_file_id": fid, "sha256": sha,
                              "attempts_bytes": attempts_bytes})
    return name


def restore(cfg, store):
    """Restore the newest checkpoint unless local state is already at least as new.

    Returns the restored checkpoint name, or None when nothing was restored.
    """
    found = [(m.group(1), f) for f in store.list_folder(cfg.control_folder_id)
             for m in [_PAT.match(f["name"] or "")] if m]
    if not found:
        return None
    stamp, newest = max(found, key=lambda x: x[0])
    tmp = os.path.join(cfg.work_dir, newest["name"])
    store.download(newest["id"], tmp)
    try:
        with zipfile.ZipFile(tmp) as z:
            meta = json.loads(z.read("CHECKPOINT.json"))
            local = os.path.getsize(cfg.attempts_path) if os.path.exists(cfg.attempts_path) else -1
            if local >= meta.get("attempts_bytes", 0):
                return None  # local log already holds everything the checkpoint has
            for info in z.infolist():
                if info.filename == "CHECKPOINT.json":
                    continue
                dest = os.path.normpath(os.path.join(cfg.state_dir, info.filename))
                if not dest.startswith(os.path.abspath(cfg.state_dir)):
                    continue  # never write outside state/
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with z.open(info) as src, open(dest, "wb") as out:
                    out.write(src.read())
    finally:
        os.remove(tmp)
    return newest["name"]

