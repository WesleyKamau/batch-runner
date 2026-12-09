"""Photo record model shared by the collectors, the merge and the coverage report.

One record = one photo of one account, keyed by (handle, media_id). The merged
manifest is a list of these. A record is either ``saved`` (a real, archived,
usable photo) or ``missing`` (a dead-image placeholder, a 0-byte file, a failed
fetch, or a row with no archived copy). Missing records stay in the manifest so
the history is kept, but they never count as photos and never block a retry.
"""
import struct

# Instagram error/dead-image placeholders are a few hundred bytes (677 B seen in
# both archives). No real photo of a usable size is this small.
PLACEHOLDER_MAX_BYTES = 2048
# At or above this long edge a copy is full resolution regardless of route.
FULL_RES_EDGE = 1080
# At or below this long edge a copy is a thumbnail/avatar: not usable for faces.
THUMB_MAX_EDGE = 320
# Routes that request fresh-signed full-size CDN URLs. A smaller copy from these
# is the native upload size, so still full resolution. The older's route capped at
# 640 px, so its copies are "provisional" unless they reach FULL_RES_EDGE:
# kept and listed separately, never counted as full resolution.
FULL_RES_SOURCES = ("instinct", "collector", "storynavigation", "storiesig.cc")

RES_RANK = {"full": 3, "provisional": 2, "unknown": 1, "thumb": 0}
MISSING_REASONS = ("zero-byte", "placeholder", "fetch-failed", "undecodable", "unarchived")

FIELDS = ("handle", "media_id", "file", "kind", "width", "height", "max_edge", "resolution",
          "bytes", "sha256", "source", "status", "missing_reason", "drive_file_id", "archive",
          "shared_content")


def media_id_from_file(name):
    """CDN filenames look like ``<asset>_<media id>_<n>_n.jpg``."""
    if not name:
        return None
    parts = name.split("/")[-1].split("_")
    if len(parts) >= 3 and parts[1].isdigit():
        return parts[1]
    return None


def _int(v):
    if v in (None, ""):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def source_of(raw, default_source=None):
    src = raw.get("source") or default_source
    if src:
        return src
    via = raw.get("via")
    if via in ("storynavigation", "storiesig.cc"):
        return "instinct"
    return via or "unknown"


def resolution_of(width, height, source):
    edge = max(width or 0, height or 0)
    if not edge:
        return "unknown", None
    if edge <= THUMB_MAX_EDGE:
        return "thumb", edge
    if edge >= FULL_RES_EDGE:
        return "full", edge
    base = (source or "").split(":")[0]
    return ("full" if base in FULL_RES_SOURCES or (source or "").startswith("collector") else "provisional"), edge


def normalize(raw, default_source=None):
    """Turn any of the known row shapes into a canonical record.

    Accepts merged-manifest rows, older manifest rows (``filename``, string
    numbers), live-manifest ``saved`` rows (``username``, ``via``) and
    new collector rows.
    """
    handle = raw.get("handle") or raw.get("username")
    fname = raw.get("file") or raw.get("filename")
    mid = str(raw.get("media_id") or media_id_from_file(fname) or "") or None
    width, height, nbytes = _int(raw.get("width")), _int(raw.get("height")), _int(raw.get("bytes"))
    source = source_of(raw, default_source)
    res, edge = resolution_of(width, height, source)
    rec = {
        "handle": handle, "media_id": mid, "file": fname, "kind": raw.get("kind") or "post_media",
        "width": width, "height": height, "max_edge": edge, "resolution": res,
        "bytes": nbytes, "sha256": raw.get("sha256") or "", "source": source,
        "status": "saved", "missing_reason": None,
        "drive_file_id": raw.get("drive_file_id"), "archive": raw.get("archive"),
        "shared_content": bool(raw.get("shared_content", False)),
    }
    if raw.get("status") == "missing":
        rec["status"], rec["missing_reason"] = "missing", raw.get("missing_reason") or "fetch-failed"
    elif raw.get("state") in ("image-fetch-failed", "image-missing"):
        rec["status"], rec["missing_reason"] = "missing", raw.get("missing_reason") or "fetch-failed"
    elif not nbytes or not rec["sha256"]:
        rec["status"], rec["missing_reason"] = "missing", "zero-byte"
    elif nbytes < PLACEHOLDER_MAX_BYTES:
        rec["status"], rec["missing_reason"] = "missing", "placeholder"
    return rec


def is_usable(rec, full_res_only=False):
    if rec.get("status") != "saved" or rec.get("kind", "post_media") != "post_media":
        return False
    if full_res_only:
        return rec.get("resolution") == "full"
    return rec.get("resolution") in ("full", "provisional", "unknown")


def saved_media_ids(recs):
    """The never-download-twice guard: media ids that are really saved.

    A missing record (placeholder, 0-byte, failed fetch, unarchived) is NOT a
    saved photo, so its id stays out of the guard and the collectors retry it.
    """
    return {r["media_id"] for r in recs if r.get("status") == "saved" and r.get("media_id")}


def image_size(data):
    """(width, height) for JPEG/PNG/WEBP headers, else (None, None). No decode."""
    if data[:3] == b"\xff\xd8\xff":
        i = 2
        while i < len(data) - 9:
            if data[i] != 0xFF:
                i += 1
                continue
            m = data[i + 1]
            if m in (0xC0, 0xC1, 0xC2):
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return w, h
            if m in (0xD8, 0xD9) or 0xD0 <= m <= 0xD7 or m == 0x01:
                i += 2
                continue
            ln = struct.unpack(">H", data[i + 2:i + 4])[0]
            i += 2 + ln
        return None, None
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        if data[12:16] == b"VP8X":
            return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
        if data[12:16] == b"VP8 ":
            return (struct.unpack("<H", data[26:28])[0] & 0x3FFF,
                    struct.unpack("<H", data[28:30])[0] & 0x3FFF)
    return None, None


def is_image(data):
    return data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n" or (
        data[:4] == b"RIFF" and data[8:12] == b"WEBP")

