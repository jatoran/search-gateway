"""Page-state detection for v2: blocked, not found, needs rendering, or content.

Deterministic structural markers decide the clear cases; a decision model (E8: jev-1.13, balanced accuracy 0.956)
decides short or suspicious pages. Substring matching on words like "captcha" is never used: on production pages
it flagged about half of real content as blocked (E5).
"""
from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from gateway.v2.llm import get_llm
from gateway.v2.settings import get_settings

CHALLENGE_TITLES = ("just a moment", "attention required", "access denied", "please verify you are a human",
                    "checking your browser", "security check", "one more step", "are you a robot",
                    "pardon our interruption", "request rejected", "403 forbidden", "forbidden")
NOT_FOUND_TITLE = re.compile(r"\b(404|page not found|not found|page (?:cannot|can't|could not) be found|no longer available)\b", re.I)
SPA_ROOTS = ('<div id="root"></div>', '<div id="app"></div>', '<div id="__next"></div>', "<app-root></app-root>",
             '<div id="root"/>', "window.__NUXT__", "__NEXT_DATA__")


def visible_text(html: str) -> str:
    t = re.sub(r"<script[^>]*>.*?</script>", " ", html or "", flags=re.S | re.I)
    t = re.sub(r"<style[^>]*>.*?</style>", " ", t, flags=re.S | re.I)
    t = re.sub(r"<noscript[^>]*>.*?</noscript>", " ", t, flags=re.S | re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", html_lib.unescape(t)).strip()


def noscript_text(html: str) -> str:
    """What a page tells visitors without JavaScript (its <noscript> blocks), which visible_text leaves out."""
    return visible_text(" ".join(re.findall(r"<noscript[^>]*>(.*?)</noscript>", html or "", flags=re.S | re.I)))


def title_of(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html or "", flags=re.S | re.I)
    return re.sub(r"\s+", " ", html_lib.unescape(m.group(1))).strip() if m else ""


def structural_block(status: Optional[int], headers: Dict[str, str], html: str) -> List[str]:
    """Vendor-specific bot-challenge and denial markers. Every check requires a short page, so a long article that
    mentions "access denied" is never flagged."""
    signals: List[str] = []
    h = {k.lower(): str(v) for k, v in (headers or {}).items()}
    low = (html or "").lower()
    text = visible_text(html)
    short = len(text) < 1500
    title = title_of(html).lower()
    if h.get("cf-mitigated", "").lower() == "challenge":
        signals.append("cf_mitigated_header")
    if short and "/cdn-cgi/challenge-platform/" in low and ("cf-chl" in low or "challenge-form" in low or "_cf_chl_opt" in low):
        signals.append("cloudflare_challenge_page")
    if short and ("incapsula incident id" in low or "_incapsula_resource" in low):
        signals.append("imperva")
    if short and "access denied" in title and "reference #" in low:
        signals.append("akamai_denied")
    if short and ("captcha-delivery.com" in low or "datadome" in h.get("server", "").lower()):
        signals.append("datadome")
    if short and ("px-captcha" in low or "_pxcaptcha" in low):
        signals.append("perimeterx")
    # AWS WAF's interstitial: HTTP 202 (challenge) or 405 (CAPTCHA), an empty page whose script from
    # *.token.awswaf.com earns a token and reloads. It sets window.gokuProps, which pages that merely embed AWS WAF's
    # SDK do not. Ballotpedia serves it to every request; the gate's model, shown an empty page, called it not_found.
    if h.get("x-amzn-waf-action", "").lower() in ("challenge", "captcha"):
        signals.append("aws_waf_header")
    if short and "window.gokuprops" in low and "awswaf.com/" in low:
        signals.append("aws_waf_challenge")
    if short and any(title.startswith(t) for t in CHALLENGE_TITLES):
        signals.append(f"challenge_title")
    if status in (401, 403, 429, 503) and short:
        signals.append(f"short_error_status_{status}")
    return signals


def looks_js_only(html: str, main_words: int) -> bool:
    """A page whose static HTML is an application shell: almost no text, or an empty SPA mount point."""
    text_len = len(visible_text(html))
    if main_words >= 50 or text_len >= 1500:
        return False
    return text_len < 500 or any(m.lower() in (html or "").lower() for m in SPA_ROOTS)


# Paragraphs a newspaper CMS (TownNews BLOX) sends encoded, for its own script to decode in the browser: each is
# "<p>...</p>" shifted by ROT47, so it begins "kAm" and ends "k^Am" (and holds "<" and ">" wherever the text has
# "k" or "m").
ENCODED_PARAGRAPH_RE = re.compile(r"kAm[^\n]{20,4000}?k\^Am")


def encoded_paragraphs(html: str) -> int:
    """How many script-decoded paragraphs the page sends (TownNews BLOX articles): text no static reader can use,
    which the browser shows once the page's script has decoded it."""
    return len(ENCODED_PARAGRAPH_RE.findall(html or ""))


def suspicious(html: str, main_words: int) -> bool:
    """Pages worth a decision-model look: short pages and pages whose title reads like an error or a check."""
    s = get_settings()
    title = title_of(html)
    return main_words < s.gate_long_page_words or bool(NOT_FOUND_TITLE.search(title)) or any(
        title.lower().startswith(t) for t in CHALLENGE_TITLES)


STATE_QUESTION = {
    "state": {"type": "choice",
              "instructions": "What is this fetched web page? Judge only from its title and text.",
              "criteria": {
                  "content": "A real page with its intended content (article, product, listing, directory, document, etc.)",
                  "blocked": "A bot check, CAPTCHA, access-denied or 'checking your browser' interstitial instead of the page",
                  "not_found": "A 'page not found', removed, expired or error page instead of the requested content"}},
}

COMPLETE_QUESTION = {
    "complete": {"type": "noul",
                 "instructions": "Does the EXTRACTION contain the page's main content (the information a reader came for: "
                                 "article body, product details and price, listed items, directory entries), compared with the "
                                 "FULL PAGE TEXT? Navigation, footers and ads do not count as main content."},
}


@dataclass
class GateVerdict:
    state: str                      # content | blocked | not_found
    source: str                     # structural | http_status | model | default
    confidence: Optional[float] = None
    signals: List[str] = field(default_factory=list)
    model_error: Optional[str] = None


async def page_state(url: str, status: Optional[int], headers: Dict[str, str], html: str, main_words: int,
                     *, mode: str = "auto") -> GateVerdict:
    """Classify a fetched page. ``mode``: auto (model only for short/suspicious pages), always, off."""
    signals = structural_block(status, headers, html)
    if signals:
        return GateVerdict("blocked", "structural", 1.0, signals)
    if status in (404, 410):
        return GateVerdict("not_found", "http_status", 1.0, [f"http_{status}"])
    if mode == "off" or (mode == "auto" and not suspicious(html, main_words)):
        return GateVerdict("content", "default")
    # A page that shows nothing until its script runs: what it tells a visitor without JavaScript is all there is to
    # judge (an unknown bot check says "enable JavaScript to verify you are not a robot"). With neither that nor a
    # title, the model would only guess, and a guessed not_found reads as gone to every client: the page stays
    # content, and the JavaScript-only path sends it to the browser.
    text = visible_text(html)
    label = "Page text"
    if not text:
        text, label = noscript_text(html), "Page text shown without JavaScript"
    if not text and not title_of(html):
        return GateVerdict("content", "default", signals=["no_text"])
    llm = get_llm()
    if not llm.available():
        return GateVerdict("content", "default", model_error="llm_unavailable")
    state = f"URL: {url}\nTitle: {title_of(html)}\n\n{label} (first 2,500 characters):\n{text[:2500]}"
    res = await llm.decide(get_settings().gate_model, state, STATE_QUESTION, purpose="page_state")
    if not res.ok:
        return GateVerdict("content", "default", model_error=res.error)
    ans = (res.data or {}).get("state") or {}
    choice = ans.get("choice")
    if choice not in ("content", "blocked", "not_found"):
        return GateVerdict("content", "default", model_error="unexpected_answer")
    conf = (ans.get("probabilities") or {}).get(choice)
    return GateVerdict(choice, "model", conf)


async def extraction_complete(url: str, extraction: str, full_text: str) -> Optional[float]:
    """Probability that the extraction holds the page's main content, or None when the model is unavailable."""
    llm = get_llm()
    if not llm.available():
        return None
    state = (f"URL: {url}\n\nEXTRACTION ({len(extraction.split())} words):\n{extraction[:6000]}\n\n"
             f"FULL PAGE TEXT ({len(full_text.split())} words, first 12,000 characters):\n{full_text[:12000]}")
    res = await llm.decide(get_settings().gate_model, state, COMPLETE_QUESTION, purpose="completeness")
    if not res.ok:
        return None
    try:
        return float(((res.data or {}).get("complete") or {}).get("noul"))
    except (TypeError, ValueError):
        return None
