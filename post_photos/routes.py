"""Anonymous, signed-out listing routes.

- ``sn``: storynavigation.com's public JSON endpoints (no account, no cookies).
- ``mirror``: storiesig.cc server-rendered profile pages.

Neither route signs in, sends cookies, or requests instagram.com. Image bytes
come from the fresh-signed CDN URLs the route returns. A login wall, a
redirect, 401/403/429, 5xx or a timeout is reported as ``cooldown``: the route
needs a rest, nothing is concluded about the account.
"""
import base64
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from . import attempts, records

SN_BASE = "https://storynavigation.com"
MIRROR_URL = "https://storiesig.cc/{h}/"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
_WALL_MARKERS = (b"/accounts/login", b"Login \xe2\x80\xa2 Instagram", b'"require_login":true',
                 b"challenge_required", b"checkpoint_required")


@dataclass
class Image:
    url: str
    kind: str
    file: str
    media_id: str = None
    post: str = None


@dataclass
class Listing:
    state: str  # ok | cooldown | error | empty
    images: list = field(default_factory=list)
    profile: dict = None
    error: str = None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None  # a redirect (often to a login page) is reported, never followed


_OPENER = urllib.request.build_opener(_NoRedirect)


def urllib_http(method, url, body=None, headers=None, timeout=30):
    """Default transport: (status, body bytes). HTTP errors return their status."""
    req = urllib.request.Request(url, data=body, method=method, headers={"User-Agent": UA, **(headers or {})})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


def is_wall(body):
    return any(m in (body or b"")[:200_000] for m in _WALL_MARKERS)


def _file_of(url):
    return url.split("?")[0].rstrip("/").split("/")[-1]


def _img(url, kind, post=None):
    fn = _file_of(url)
    return Image(url=url, kind=kind, file=fn, media_id=records.media_id_from_file(fn), post=post)


def _b64(s):
    try:
        return base64.b64decode(s).decode() if s else None
    except Exception:
        return None


def _transport_error(status, body):
    if status in (301, 302, 303, 307, 308):
        return Listing("cooldown", error=f"http-{status}-redirect")
    err = f"http-{status}"
    return Listing("cooldown" if attempts.is_cooldown_error(err) else "error", error=err)


def _call(http, method, url, body=None, headers=None, timeout=30):
    try:
        return http(method, url, body=body, headers=headers, timeout=timeout), None
    except Exception as e:  # network trouble = cooldown, never a verdict
        return None, Listing("cooldown", error=f"error: {type(e).__name__} {e}")


class StoryNavigationRoute:
    name = "storynavigation"

    def __init__(self, http, max_post_images=12):
        self.http, self.max = http, max_post_images

    def _post(self, path, payload, handle):
        hdr = {"Content-Type": "application/json", "Referer": f"{SN_BASE}/user/{handle}/"}
        return _call(self.http, "POST", SN_BASE + path, json.dumps(payload).encode(), hdr)

    def listing(self, handle):
        resp, failed = self._post("/mystorysaver-data/get-user-medias", {"user_name": handle}, handle)
        if failed:
            return failed
        status, body = resp
        if is_wall(body):
            return Listing("cooldown", error="login-wall")
        if status != 200:
            return _transport_error(status, body)
        try:
            medias = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return Listing("error", error="unparseable-medias")
        if not isinstance(medias, list):
            medias = []
        imgs = []
        for p in medias[: self.max]:
            pid = p.get("id")
            if p.get("sidecarItems"):
                for it in p["sidecarItems"]:
                    u = None if it.get("isVideo") else _b64(it.get("display_url"))
                    if u:
                        imgs.append(_img(u, "post_media", pid))
            else:
                u = _b64(p.get("thumbnailUrl"))
                if u:
                    imgs.append(_img(u, "post_media", pid))
        profile = None
        resp, failed = self._post("/mystorysaver-data/get-user-profile", {"userName": handle}, handle)
        if not failed and resp[0] == 200 and not is_wall(resp[1]):
            try:
                prof = json.loads(resp[1])
                ai = prof.get("accountInfo") or {}
                profile = {"found": bool(prof.get("found", True))}
                priv = ai.get("isPrivate", ai.get("is_private"))
                if priv is not None:
                    profile["is_private"] = bool(priv)
                for k in ("postsCount", "mediaCount", "media_count", "posts"):
                    if isinstance(ai.get(k), int):
                        profile["posts_count"] = ai[k]
                        break
                pfp = _b64(ai.get("profilePicUrl"))
                if pfp:
                    imgs.append(_img(pfp, "profile_picture"))
            except (ValueError, AttributeError):
                profile = None
        return Listing("ok" if imgs else "empty", imgs, profile)


def parse_mirror_page(html, max_post_images=12):
    """Prefer the embedded profile-data JSON (render-time signed URLs)."""
    files = {}

    def add(u, kind, pid=None):
        if not u or not re.search(r"\.(jpg|jpeg|webp)(\?|$)", u):
            return
        fn = _file_of(u)
        if fn not in files:
            files[fn] = _img(u, kind, pid)

    m = re.search(r'<script id="profile-data" type="application/json">(.*?)</script>', html, re.S)
    if m:
        try:
            data = json.loads(m.group(1).replace("&amp;", "&"))
        except json.JSONDecodeError:
            data = None
        if data:
            for it in data.get("items") or []:
                pid = it.get("id")
                if it.get("isVideo"):
                    add(it.get("thumb"), "post_media", pid)
                else:
                    add(it.get("src"), "post_media", pid)
                    for u in it.get("srcs") or []:
                        add(u, "post_media", pid)
            user = data.get("user") or {}
            add(user.get("img_hd") or user.get("img"), "profile_picture")
    if not files:
        un = html.replace("\\/", "/").replace("\\u0026", "&").replace("&amp;", "&")
        for u in re.findall(r"https://[^\s\"'<>\\]+cdninstagram\.com[^\s\"'<>\\]*", un):
            kind = "profile_picture" if ("t51." in u and "-19/" in u) or "s150x150" in u else "post_media"
            add(u, kind)
    posts = [v for v in files.values() if v.kind == "post_media"][:max_post_images]
    pfps = [v for v in files.values() if v.kind == "profile_picture"][:1]
    return posts + pfps


def mirror_profile(html):
    """Profile facts from the page's embedded data: found, is_private, posts_count (only when certain)."""
    m = re.search(r'<script id="profile-data" type="application/json">(.*?)</script>', html, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(1).replace("&amp;", "&"))
    except json.JSONDecodeError:
        return None
    user = data.get("user") or {}
    prof = {"found": True}
    if user.get("is_private") is not None:
        prof["is_private"] = bool(user["is_private"])
    if prof.get("is_private") is False and not (data.get("items") or []) and not data.get("postsError"):
        prof["posts_count"] = 0
    return prof


class MirrorRoute:
    name = "storiesig.cc"

    def __init__(self, http, max_post_images=12):
        self.http, self.max = http, max_post_images

    def listing(self, handle):
        resp, failed = _call(self.http, "GET", MIRROR_URL.format(h=handle),
                             headers={"Accept": "text/html,application/xhtml+xml,*/*"}, timeout=25)
        if failed:
            return failed
        status, body = resp
        if is_wall(body):
            return Listing("cooldown", error="login-wall")
        if status == 404:
            return Listing("gone", error="http-404")
        if status != 200:
            return _transport_error(status, body)
        html = body.decode("utf-8", errors="ignore")
        imgs = parse_mirror_page(html, self.max)
        return Listing("ok" if imgs else "empty", imgs, mirror_profile(html))


def make(name, http, max_post_images):
    return {"sn": StoryNavigationRoute, "mirror": MirrorRoute}[name](http, max_post_images)

