"""React streaming server rendering put back together the way the page's own inline runtime does in a browser.

A page streamed with Suspense (React 18 and 19, so Next.js App Router pages among others) arrives with holes: a
``<template id="P:5">`` placeholder, or a boundary ``<!--$?--><template id="B:2"></template>Loading...<!--/$-->``
whose fallback stands where the content belongs. The finished pieces follow further down the document in hidden
containers (``<div hidden id="S:5">``; inside tables ``<table hidden><tr id="S:5">`` and its kin), each with a small
instruction that moves it into its hole: a script ``$RS("S:5","P:5")`` or ``$RC("B:2","S:7")``, or under a strict
Content-Security-Policy a ``<template data-rsi data-sid data-pid>`` / ``<template data-rci data-bid data-sid>``.

A browser runs those instructions; a static fetch does not, so the converted page carried spinners and placeholders
in place and the real content out of order at its end. ThePointsGuy's transfer-partner table came out as 53
fragments: three intact rows, then one table per row with no header and one table per cell with no row.
``resolve_streamed_html`` applies the instructions in document order, as the browser would.
"""

from __future__ import annotations

import logging
import re
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# Both must appear before the page is worth parsing: an instruction, and a hidden segment container to move.
INSTRUCTION_RE = re.compile(r'\$R[SCR]\(\s*"|data-r[scr]i\b')
SEGMENT_RE = re.compile(r'\bid="[^"<>]{0,64}S:[0-9a-f]+"')
CALL_RE = re.compile(r'\$R([SCR])\(\s*"([^"]{1,80})"\s*,\s*"([^"]{1,80})"')
STREAM_ID_RE = re.compile(r"[SPB]:[0-9a-f]+$")
OPENERS = {"$", "$?", "$~", "$!", "&"}   # Suspense and Activity boundary start comments (React 18 and 19)
CLOSERS = {"/$", "/&"}


def needs_resolution(html: str) -> bool:
    """Whether the HTML still holds streamed segments waiting for their instructions (cheap: two regex scans)."""
    return bool(html) and INSTRUCTION_RE.search(html) is not None and SEGMENT_RE.search(html) is not None


def resolve_streamed_html(html: str) -> Tuple[str, Dict[str, int]]:
    """The HTML with every streamed segment moved into its placeholder or boundary, and counts of what moved
    (``segments``, ``boundaries``, ``unresolved``). The counts are empty only when the page did not look streamed;
    a page that looked streamed always gets them, even all zero. Never raises: a page the resolver cannot handle
    comes back unchanged."""
    if not needs_resolution(html):
        return html, {}
    try:
        return _resolve(html)
    except Exception as e:  # a resolver bug must never cost the page
        logger.warning("streamed html resolution failed", extra={"extra_fields": {
            "component": "streamed_html", "error": repr(e)[:300], "chars": len(html)}})
        return html, {"segments": 0, "boundaries": 0, "unresolved": 0, "failed": 1}


def _resolve(html: str) -> Tuple[str, Dict[str, int]]:
    from bs4 import BeautifulSoup, Comment

    # html.parser keeps the markup as written: a placeholder sitting directly inside a <tr> stays there, where an
    # HTML5 parser would foster-parent it out of the table before the cells could arrive.
    soup = BeautifulSoup(html, "html.parser")
    ids = {el["id"]: el for el in soup.find_all(id=STREAM_ID_RE)}
    calls, carriers = [], []
    for el in soup.find_all(["script", "template"]):
        if el.name == "script":
            found = CALL_RE.findall(el.string or "")
            calls.extend(found)
        elif el.has_attr("data-rsi"):
            found = [("S", el.get("data-sid") or "", el.get("data-pid") or "")]
            calls.extend(found)
        elif el.has_attr("data-rci") or el.has_attr("data-rri"):
            found = [("C", el.get("data-bid") or "", el.get("data-sid") or "")]
            calls.extend(found)
        else:
            found = []
        if found:
            carriers.append(el)
    if not calls:   # the markers were page text (an article about React), not instructions
        return html, {"segments": 0, "boundaries": 0, "unresolved": 0}
    # Instructions are applied the way React 19 batches them: every call is accepted while the document is still as
    # served, then they run in order. A boundary that sat inside an earlier boundary's fallback goes away with that
    # fallback, and its content with it, exactly as in the browser.
    stats = {"segments": 0, "boundaries": 0, "unresolved": 0}
    for kind, first, second in calls:
        if kind == "S":
            ok = _complete_segment(ids.get(first), ids.get(second))
            stats["segments" if ok else "unresolved"] += 1
        else:
            ok = _complete_boundary(ids.get(first), ids.get(second), Comment)
            stats["boundaries" if ok else "unresolved"] += 1
    # The applied instructions go too, so resolved HTML no longer looks streamed (resolving it again is a no-op).
    for el in carriers:
        el.decompose()
    return str(soup), stats


def _complete_segment(segment, placeholder) -> bool:
    """``$RS``: the segment container's children go where the placeholder stands; both disappear."""
    if segment is None or placeholder is None or segment.parent is None or placeholder.parent is None:
        return False
    wrapper = segment.parent
    for child in list(segment.contents):
        placeholder.insert_before(child)
    segment.decompose()
    placeholder.decompose()
    _drop_empty_wrapper(wrapper)
    return True


def _complete_boundary(boundary, segment, comment_type) -> bool:
    """``$RC`` (and ``$RR``, the same with stylesheets): the boundary's fallback, from its template up to the
    matching end comment, gives way to the segment container's children, and the start comment reads ``$``."""
    if segment is None or segment.parent is None:
        return False
    wrapper = segment.parent
    if boundary is None or boundary.parent is None:
        # The boundary is gone (the client took it over): the browser drops the segment unused.
        segment.decompose()
        _drop_empty_wrapper(wrapper)
        return False
    start: Optional[object] = boundary.previous_sibling
    parent = boundary.parent
    segment.extract()
    node, depth = boundary, 0
    while node is not None:
        if isinstance(node, comment_type):
            data = str(node)
            if data in CLOSERS:
                if depth == 0:
                    break
                depth -= 1
            elif data in OPENERS:
                depth += 1
        following = node.next_sibling
        node.extract()
        node = following
    for child in list(segment.contents):
        if node is not None:
            node.insert_before(child)
        else:
            parent.append(child)
    segment.decompose()
    if isinstance(start, comment_type):
        start.replace_with(comment_type("$"))
    _drop_empty_wrapper(wrapper)
    return True


def _drop_empty_wrapper(el) -> None:
    """React leaves the ``<table hidden>`` it wrapped a table-context segment in; once emptied it is removed, so it
    does not come out as an empty table."""
    while el is not None and getattr(el, "name", None) in ("table", "tbody"):
        if el.find(True) is not None or el.get_text(strip=True):
            return
        table = el if el.name == "table" else el.find_parent("table")
        if table is None or not table.has_attr("hidden"):
            return
        parent = el.parent
        el.decompose()
        el = parent
