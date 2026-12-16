"""v2 monitoring: fetch through the extract pipeline, reduce each page to stable fields, and compare with the last
observation stored for the same client and URL.

Fields (measured in E7):
- with a caller's ``schema``: the structured fields answered from the page (``fields.py``), cached with the page so
  an unchanged page costs no model call;
- product pages: name, price, currency, availability, SKU and stock label from schema.org data and the visible
  labels next to the H1 (they matched the rendered page on 98-100% of one shop's products);
- other pages: title and a hash of the main content, or with ``mode: "full"`` of the whole page without navigation,
  header and footer: main-content extraction can drop a listing's items (a page of open opportunities lost one of
  its five), and a watcher of such a page must see each one come and go.

``change`` is ``new`` on first sight, then ``changed`` or ``unchanged``. ``state`` is ``ok`` or ``gone`` (HTTP
404/410 or a not-found page). A blocked or failed fetch is ``unknown``: nothing was observed, so the stored state
is left alone.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Dict, List, Optional

from gateway.v2 import store
from gateway.v2.content import analyze_html, words
from gateway.v2.extract import ExtractOpts, Page, Pipeline

PRODUCT_KEYS = ("name", "price", "currency", "availability", "sku", "stock")


def _price(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        return round(float(str(v).replace(",", "").replace("$", "").strip()), 2)
    except ValueError:
        return None


MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
MD_TARGET_RE = re.compile(r"\]\([^)]*\)")   # a link's target, whatever its text holds ("[[email protected]](...)")


def _content_hash(text: str) -> str:
    norm = re.sub(r"\s+", " ", (text or "")).strip().lower()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


# How a full-mode page is hashed: its items (text between blank lines, or from a line starting a list item, heading
# or table row) in any order. LapCabby's DeskCabby listing shows the same products in a new order on most loads,
# which read as a change twice in eight minutes (2026-10-26); a new, removed or edited item still changes the hash.
# "blocks" split at blank lines only, and a card's last line ran into the next card, so a reorder still moved it.
# The method is stored with the fields (None: the page's text in order, before), and an observation hashed another
# way is compared with this page hashed that way, so a new method is never read as a change.
FULL_HASH = "items"
ITEM_SPLIT_RE = re.compile(r"\n\s*\n|\n(?=[ \t]*(?:[-*+•]\s|\d{1,3}[.)]\s|#{1,6}\s|\|))")


def _full_hash(text: str, method: Optional[str]) -> str:
    if method not in ("blocks", "items"):
        return _content_hash(text)
    split = re.compile(r"\n\s*\n") if method == "blocks" else ITEM_SPLIT_RE
    parts = sorted(re.sub(r"\s+", " ", b).strip().lower() for b in split.split(text or "") if b.strip())
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def page_text(full_md: str) -> str:
    """The whole page's text from its full-mode Markdown: images dropped and links reduced to their text, so a
    rotating image, a link's tracking parameters or Cloudflare's email obfuscation (a new random target on every
    load: federallabs.org) are not a change."""
    return MD_TARGET_RE.sub("]", MD_IMAGE_RE.sub(" ", full_md or ""))


async def page_fields(page: Page, full: bool = False, method: Optional[str] = FULL_HASH) -> Dict[str, Any]:
    """Stable fields for one ok page; ``full`` hashes the whole page (``mode: "full"``) instead of its main content,
    by ``method`` (``FULL_HASH``; another to compare the page with an observation hashed that way)."""
    if page.kind == "html":
        a = page.analysis or analyze_html(page.body, page.final_url or page.url)
        product = a.structured.get("product") or {}
        labels = a.structured.get("labels") or {}
        if product or labels.get("sku"):
            return {"kind": "product", "name": product.get("name") or labels.get("h1"), "price": _price(product.get("price")),
                    "currency": product.get("currency"), "availability": product.get("availability"),
                    "sku": labels.get("sku") or product.get("sku"), "stock": labels.get("stock")}
        if full:
            text = page_text(a.full_md) or a.full_text
            return _full_fields(a.title, text, method)
        main = a.article_text or a.article_md or a.full_text
        return {"kind": "page", "title": a.title, "content_hash": _content_hash(main), "words": words(main)}
    if full:
        return _full_fields(page.meta.get("title"), page.body, method)
    return {"kind": "page", "title": page.meta.get("title"), "content_hash": _content_hash(page.body), "words": words(page.body)}


def _full_fields(title: Optional[str], text: str, method: Optional[str]) -> Dict[str, Any]:
    out = {"kind": "page", "scope": "full", "title": title, "content_hash": _full_hash(text, method), "words": words(text)}
    return {**out, "hash": method} if method else out


def fingerprint(state: str, fields: Dict[str, Any]) -> str:
    stable = {k: v for k, v in fields.items() if k != "words"}
    return hashlib.sha256(json.dumps([state, stable], sort_keys=True, default=str).encode()).hexdigest()[:16]


def diff(prev: Dict[str, Any], cur: Dict[str, Any]) -> List[str]:
    keys = set(prev) | set(cur)
    return sorted(k for k in keys if k != "words" and prev.get(k) != cur.get(k))


async def run_monitor(pipe: Pipeline, urls: List[str], opts: ExtractOpts, *, include_content: bool) -> List[Dict[str, Any]]:
    pages, items = await pipe.extract_many(urls, opts, include_content=include_content)
    out: List[Dict[str, Any]] = []
    for url, page, item in zip(urls, pages, items):
        out.append(await _observe(pipe.client_id, url, page, item, include_content, full=opts.mode == "full"))
    return out


def reading(tier: Optional[str]) -> str:
    """What a fetch tier's text is a rendering of: the page's own HTML (static, browser), Keenable's copy of it, or a
    paid reader's. Two renderings of one page hash differently even when the page has not changed."""
    if tier in (None, "static", "browser"):
        return "page"
    return "keenable" if tier.startswith("keenable") else tier


def _previous(prev: store.MonitorState) -> Dict[str, Any]:
    out = {"state": prev.status, "fields": prev.fields, "last_checked": prev.last_checked}
    if prev.fields_version:
        out["fields_version"] = prev.fields_version
    if prev.tier:
        out["tier"] = prev.tier
    return out


async def _observe(client_id: str, url: str, page: Page, item: Dict[str, Any], include_content: bool,
                   full: bool = False) -> Dict[str, Any]:
    res: Dict[str, Any] = {"url": url, "http_status": item.get("http_status"), "tier": item.get("tier"),
                           "cache": item.get("cache"), "final_url": item.get("final_url")}
    if item.get("snapshot"):
        res["snapshot"] = item["snapshot"]
    prev = store.monitor_get(client_id, url)
    data = item.get("data")
    if page.state == "ok" and data is not None and (data.get("error") or data.get("partial")):
        # The caller's fields could not be read, or only part of the page was (model unavailable): nothing
        # observed, stored state left alone, so a missing piece never reads as a change.
        message = data.get("error") or (f"partial: {data.get('failed_chunks') or 0} piece(s) of the page unanswered, "
                                        f"{data.get('truncated_chunks') or 0} cut off")
        res.update({"state": "unknown", "change": "unknown", "error": {"code": "fields_unavailable",
                                                                     "message": message}})
        if prev is not None:
            res["previous"] = _previous(prev)
        return res
    if page.state in ("ok", "not_found"):
        state = "ok" if page.state == "ok" else "gone"
        version = None
        if state == "ok" and data is not None:
            fields = {"kind": "schema", **(data.get("values") or {})}
            res["evidence"] = data.get("evidence")
            version = data.get("fields_version")
            res["fields_version"] = version
        else:
            fields = await page_fields(page, full) if state == "ok" else {}
        fp = fingerprint(state, fields)
        tier = item.get("tier")
        hashed = data is None and state == "ok"       # page fields, a hash of one rendering of the page
        readings = dict(prev.readings) if prev is not None else {}
        if prev is not None and prev.status == "ok" and prev.tier and reading(prev.tier) not in readings:
            readings[reading(prev.tier)] = {"fingerprint": prev.fingerprint, "fields": prev.fields,
                                            "checked": prev.last_checked, "tier": prev.tier}
        # What this observation is compared with: the previous one, or, when the page was read from another
        # rendering than last time (B&H's own HTML, then Keenable's copy when its bot check answered), that
        # rendering's own last observation, since two renderings hash differently whatever the page did. Schema
        # fields are values copied from the page, so they are compared with the previous observation as usual.
        base = _previous(prev) if prev is not None else None
        base_fp = prev.fingerprint if prev is not None else None
        first_rendering = False
        if prev is not None and hashed and prev.status == "ok" and prev.tier and reading(prev.tier) != reading(tier):
            seen = readings.get(reading(tier))
            if seen:
                base = {"state": "ok", "fields": seen["fields"], "last_checked": seen["checked"], "tier": seen.get("tier")}
                base_fp = seen["fingerprint"]
            else:
                first_rendering = True
        # A full page observed when it was hashed another way (in the page's order before FULL_HASH): compared with
        # this page hashed that way.
        legacy = None
        if (hashed and base is not None and base["fields"].get("scope") == "full" and base["fields"].get("kind") == "page"
                and fields.get("hash") and base["fields"].get("hash") != fields.get("hash")):
            legacy = await page_fields(page, full, method=base["fields"].get("hash"))
        if prev is None:
            change, changed_fields = "new", []
        elif first_rendering:
            change, changed_fields = "unknown", []
        elif base_fp in (fp, fingerprint(state, legacy) if legacy else None):
            change, changed_fields = "unchanged", []
        else:
            assert base is not None
            change = "changed"
            changed_fields = (["state"] if base["state"] != state else []) + diff(base["fields"], legacy or fields)
        if hashed:
            readings[reading(tier)] = {"fingerprint": fp, "fields": fields, "checked": int(time.time()), "tier": tier}
        saved = store.monitor_put(client_id, url, fp, state, page.http_status, fields, change == "changed",
                                  fields_version=version, tier=tier, readings=readings)
        res.update({"state": state, "change": change, "fields": fields, "fingerprint": fp,
                    "first_seen": saved.first_seen, "last_changed": saved.last_changed})
        if first_rendering:
            assert prev is not None
            res["previous"] = _previous(prev)
            res["error"] = {"code": "reading_changed", "message": (
                f"read from {tier} after {prev.tier}: the first reading of this rendering of the page, so nothing is "
                "compared; later readings of it are compared with this one")}
        if change == "changed":
            assert prev is not None and base is not None
            res["changed_fields"] = changed_fields
            res["previous"] = base
            # The gateway's extraction rules changed since the last answer, so a changed value may be a corrected
            # reading of an unchanged page rather than a change on it.
            if version and prev.fields_version and prev.fields_version != version:
                res["fields_version_changed"] = {"from": prev.fields_version, "to": version}
    else:
        res.update({"state": "unknown", "change": "unknown", "error": item.get("error") or {"code": page.state}})
        if prev is not None:
            res["previous"] = _previous(prev)
    if include_content and page.state == "ok":
        for k in ("title", "content", "content_type", "content_mode", "structured", "words", "truncated"):
            if k in item:
                res[k] = item[k]
    if item.get("warnings"):
        res["warnings"] = item["warnings"]
    return res
