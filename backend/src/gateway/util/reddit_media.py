"""
Reddit media resolution pipeline (``POST /v1/reddit/media``).

Turns a raw Reddit t3 post into normalized media items with directly-fetchable
public CDN URLs. Hybrid strategy:

  * Hot path (no process spawn):
      imgur .gifv/.mp4 rewrite  ->  reddit_video.fallback_url  ->  galleries
      ->  preview images  ->  direct link
  * Cold path (gallery-dl shell-out, rare, bounded):
      imgur albums/pages and other linked pages.

A deployment can resolve further sites itself with an optional module (``link_resolver``).

Constraints honored:
  - Per-item failure isolation: any resolver failure drops just that post's media
    (returns []), never raises into the batch.
  - The Reddit OAuth bearer is NEVER sent to external hosts (separate httpx client).
  - Standalone GIFs are dropped (type == "gif"); animated content survives only as mp4.
  - Native reddit video uses fallback_url as-is (video-only / silent — by design).
"""

import asyncio
import importlib.util
import logging
import re
import sys
from typing import Any, Dict, List, Optional, Protocol

from gateway.util.local_modules import local_module

logger = logging.getLogger(__name__)

_GALLERYDL_AVAILABLE = importlib.util.find_spec("gallery_dl") is not None

_IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp")
_VID_EXTS = (".mp4", ".webm")
_REDDIT_HOSTS = ("reddit.com", "redd.it")


def gallerydl_available() -> bool:
    return _GALLERYDL_AVAILABLE


def _unescape(u: Optional[str]) -> Optional[str]:
    return u.replace("&amp;", "&") if u else u


def _classify_ext(url: str):
    """Return (type, ext) where type is 'video' | 'image' | 'gif'."""
    low = url.split("?")[0].lower()
    if low.endswith(".gifv"):
        return "video", ".mp4"
    for e in _VID_EXTS:
        if low.endswith(e):
            return "video", e
    if low.endswith(".gif"):
        return "gif", ".gif"
    for e in _IMG_EXTS:
        if low.endswith(e):
            return "image", e
    return "image", ""


def _is_external(url: str) -> bool:
    if not url.lower().startswith("http"):
        return False
    host = url.split("/")[2].lower() if "://" in url else ""
    return not any(host == h or host.endswith("." + h) for h in _REDDIT_HOSTS)


def _media_item(external_id, mtype, remote_url, thumb, width, height, pid, idx, ext=None) -> Dict[str, Any]:
    if ext is None:
        _, ext = _classify_ext(remote_url or "")
    return {
        "external_id": external_id,
        "type": mtype,
        "filename": f"{pid}_{idx}{ext or ''}",
        "ext": ext or "",
        "width": width,
        "height": height,
        "file_size": None,
        "remote_url": remote_url,
        "thumbnail_url": thumb,
    }


class LinkResolver(Protocol):
    """Media of single linked sites, from a deployment's own ``gateway.local.links``."""

    async def resolve(self, url: str, pid: Optional[str], enable_gallerydl: bool) -> Optional[List[Dict[str, Any]]]:
        """The link's media items (empty when its site has none to give), or None for a site it does not handle."""

    async def aclose(self) -> None: ...


def link_resolver(user_agent: str) -> Optional[LinkResolver]:
    """A new resolver when this build has the module, else None: every link then takes the generic path."""
    module = local_module("links")
    return module.LinkResolver(user_agent) if module is not None else None


async def gallerydl_urls(url: str, timeout: float = 20.0) -> List[str]:
    """Cold-path resolver: shell out to gallery-dl -g. Bounded by timeout; never raises."""
    if not _GALLERYDL_AVAILABLE:
        return []
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "gallery_dl", "-g", url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            return []
        lines = out.decode(errors="replace").splitlines()
        return [ln.strip() for ln in lines if ln.strip().startswith("http")]
    except Exception as e:
        logger.warning("gallery-dl failed for %s: %s", url, e)
        return []


def _items_from_urls(urls: List[str], pid: str) -> List[Dict[str, Any]]:
    out = []
    for i, u in enumerate(urls):
        mtype, ext = _classify_ext(u)
        out.append(_media_item(f"{pid}_gdl{i}", mtype, u, None, None, None, pid, i, ext))
    return out


def _imgur_item(url: str, pid: str) -> Dict[str, Any]:
    low = url.lower()
    if low.endswith(".gifv"):
        remote = re.sub(r"\.gifv$", ".mp4", url, flags=re.I)
        thumb = re.sub(r"\.gifv$", "l.jpg", url, flags=re.I)
    else:  # .mp4
        remote = url
        thumb = re.sub(r"\.mp4", "l.jpg", url, flags=re.I)
    return _media_item(f"{pid}_imgur", "video", remote, thumb, None, None, pid, 0, ".mp4")


async def _extract_external(pid, url, links: Optional[LinkResolver], enable_gallerydl: bool) -> List[Dict[str, Any]]:
    low = url.lower()

    # Sites an optional module resolves
    if links is not None:
        items = await links.resolve(url, pid, enable_gallerydl)
        if items is not None:
            return items

    # Imgur direct video (bespoke rewrite)
    if "imgur.com" in low and (".gifv" in low or ".mp4" in low):
        return [_imgur_item(url, pid)]

    # Cold path: external album/page/unknown host that isn't a plain direct-media link
    if enable_gallerydl and _is_external(url) and _classify_ext(url)[1] == "":
        return _items_from_urls(await gallerydl_urls(url), pid)

    return []


def _video_poster(post) -> Optional[str]:
    """Poster for a native reddit video, pulled from preview.images[] (~320px)."""
    images = (post.get("preview") or {}).get("images") or []
    if not images:
        return None
    return _pick_thumb(images[0])


def _reddit_video_item(post, pid) -> Optional[Dict[str, Any]]:
    sm = post.get("secure_media") or post.get("media") or {}
    rv = (sm or {}).get("reddit_video") or {}
    fb = rv.get("fallback_url")
    if not fb:
        return None
    return _media_item(f"{pid}_video", "video", _unescape(fb), _video_poster(post),
                       rv.get("width"), rv.get("height"), pid, 0, ".mp4")


def _pick_thumb(img) -> Optional[str]:
    res = img.get("resolutions") or []
    if not res:
        return _unescape((img.get("source") or {}).get("url"))
    cand = [r for r in res if (r.get("width") or 0) >= 320]
    pick = min(cand, key=lambda r: r["width"]) if cand else res[-1]
    return _unescape(pick.get("url"))


def _preview_items(post, pid) -> List[Dict[str, Any]]:
    images = (post.get("preview") or {}).get("images") or []
    out = []
    for i, img in enumerate(images):
        variants = img.get("variants") or {}
        mp4 = (variants.get("mp4") or {}).get("source") or {}
        if mp4.get("url"):
            out.append(_media_item(f"{pid}_img{i}", "video", _unescape(mp4["url"]),
                                   _pick_thumb(img), mp4.get("width"), mp4.get("height"), pid, i, ".mp4"))
            continue
        src = img.get("source") or {}
        u = _unescape(src.get("url"))
        if not u:
            continue
        mtype, ext = _classify_ext(u)
        out.append(_media_item(f"{pid}_img{i}", mtype, u, _pick_thumb(img),
                               src.get("width"), src.get("height"), pid, i, ext))
    return out


def _gallery_thumb(meta) -> Optional[str]:
    p = meta.get("p") or []
    if not p:
        return None
    cand = [x for x in p if (x.get("x") or 0) >= 320]
    pick = min(cand, key=lambda x: x["x"]) if cand else p[-1]
    return _unescape(pick.get("u"))


def _gallery_items(post, pid) -> List[Dict[str, Any]]:
    mm = post.get("media_metadata") or {}
    gd = (post.get("gallery_data") or {}).get("items") or []
    order = [it.get("media_id") for it in gd] or list(mm.keys())
    out = []
    for i, mid in enumerate(order):
        meta = mm.get(mid) or {}
        if meta.get("status") != "valid" or meta.get("e") != "Image":
            continue
        s = meta.get("s") or {}
        u = _unescape(s.get("u"))
        if not u:
            continue
        mtype, ext = _classify_ext(u)
        out.append(_media_item(mid, mtype, u, _gallery_thumb(meta), s.get("x"), s.get("y"), pid, i, ext))
    return out


def _direct_item(post, pid) -> Optional[Dict[str, Any]]:
    url = post.get("url_overridden_by_dest") or post.get("url") or ""
    low = url.split("?")[0].lower()
    if low.endswith(".gifv"):
        return _media_item(f"{pid}_direct", "video", re.sub(r"\.gifv$", ".mp4", url, flags=re.I),
                           None, None, None, pid, 0, ".mp4")
    if low.endswith(_IMG_EXTS + _VID_EXTS + (".gif",)):
        mtype, ext = _classify_ext(url)
        return _media_item(f"{pid}_direct", mtype, url, None, None, None, pid, 0, ext)
    return None


def _extract_native(post, pid) -> List[Dict[str, Any]]:
    rv = _reddit_video_item(post, pid)
    if rv:
        return [rv]
    if post.get("is_gallery"):
        g = _gallery_items(post, pid)
        if g:
            return g
    if post.get("preview"):
        c = _preview_items(post, pid)
        if c:
            return c
    d = _direct_item(post, pid)
    if d:
        return [d]
    return []


async def extract_post_media(post: Dict[str, Any], links: Optional[LinkResolver],
                             enable_gallerydl: bool = True) -> List[Dict[str, Any]]:
    """Resolve a single raw t3 post into normalized media items (may be empty)."""
    try:
        pid = post.get("id")
        url = post.get("url_overridden_by_dest") or post.get("url") or ""
        items = await _extract_external(pid, url, links, enable_gallerydl)
        if not items:
            items = _extract_native(post, pid)
        return [it for it in items if it.get("type") != "gif" and it.get("remote_url")]
    except Exception as e:  # per-item isolation: never break the batch
        logger.warning("media extraction failed for post %s: %s", post.get("id"), e)
        return []


def build_post(post: Dict[str, Any], media: List[Dict[str, Any]]) -> Dict[str, Any]:
    pid = post.get("id")
    permalink = post.get("permalink") or ""
    full_permalink = f"https://reddit.com{permalink}" if permalink.startswith("/") else permalink
    return {
        "external_id": pid,
        "title": post.get("title"),
        "description": (post.get("selftext") or "")[:1000],
        "score": int(post.get("score") or 0),
        "author": post.get("author") or "[deleted]",
        "permalink": full_permalink,
        "created_at": int(post.get("created_utc") or 0),
        "media": media,
    }
