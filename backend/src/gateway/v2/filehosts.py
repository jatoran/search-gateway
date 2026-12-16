"""File-sharing links read as the files they share.

A Google Drive or Dropbox sharing link opens a viewer page: script-built chrome around a file the page itself does not
contain ("RFQ_2026_Office_Standing_Desks.pdf File Download Ctrl+D ..."). Fetched, rendered or looked up in a
search index, it reads as a short page that looks fine and says nothing, so the file was silently never read
(a school district's RFQ, linked from its bid page as a Drive file). The static tier fetches the file's own
download address instead; the other tiers are not tried, since each of them can only return the viewer.

| Link | Fetched as |
|---|---|
| ``drive.google.com/file/d/<id>/...``, ``/open?id=``, ``/uc?id=`` | ``drive.google.com/uc?export=download&id=<id>`` |
| ``docs.google.com/document/d/<id>/...`` | ``.../export?format=docx`` |
| ``docs.google.com/spreadsheets/d/<id>/...`` | ``.../export?format=xlsx`` |
| ``docs.google.com/presentation/d/<id>/...`` | ``.../export/pdf`` |
| ``dropbox.com/s/...``, ``/scl/fi/...`` | the same link with ``dl=1`` |

A Drive file too large for Google's virus scan answers its download with a confirmation form; the form's own
download address is followed once (``confirm_url``). A file that is not shared publicly redirects to Google's sign-in
(``needs_sign_in``).
"""
from __future__ import annotations

import html as htmllib
import re
from typing import Optional
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

FILE_ID = r"[A-Za-z0-9_-]{10,}"
DRIVE_FILE_RE = re.compile(rf"^/file/d/({FILE_ID})")
DOCS_RE = re.compile(rf"^/(document|spreadsheets|presentation)/d/({FILE_ID})")
DOCS_EXPORT = {"document": "/export?format=docx", "spreadsheets": "/export?format=xlsx", "presentation": "/export/pdf"}
DROPBOX_HOSTS = {"www.dropbox.com", "dropbox.com"}

FORM_RE = re.compile(r'<form[^>]*\bid="download-form"[^>]*>(.*?)</form>', re.I | re.S)
ACTION_RE = re.compile(r'\baction="([^"]+)"', re.I)
INPUT_RE = re.compile(r'<input[^>]*\btype="hidden"[^>]*>', re.I)
NAME_RE = re.compile(r'\bname="([^"]*)"', re.I)
VALUE_RE = re.compile(r'\bvalue="([^"]*)"', re.I)


def _drive_id(path: str, query: str) -> Optional[str]:
    m = DRIVE_FILE_RE.match(path)
    if m:
        return m.group(1)
    if path.rstrip("/") in ("/open", "/uc", "/download"):
        fid = (parse_qs(query).get("id") or [None])[0]
        if fid and re.fullmatch(FILE_ID, fid):
            return fid
    return None


def direct_url(url: str) -> Optional[str]:
    """The download address of a file-sharing link, or None when ``url`` is not one."""
    try:
        p = urlsplit(url)
    except ValueError:
        return None
    host = (p.hostname or "").lower()
    if host in ("drive.google.com", "docs.google.com"):
        m = DOCS_RE.match(p.path) if host == "docs.google.com" else None
        if m:
            kind, fid = m.groups()
            return f"https://docs.google.com/{kind}/d/{fid}{DOCS_EXPORT[kind]}"
        fid = _drive_id(p.path, p.query)
        if fid:
            return f"https://drive.google.com/uc?export=download&id={fid}"
        return None
    if host in DROPBOX_HOSTS and p.path.startswith(("/s/", "/scl/fi/")):
        query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k != "dl"] + [("dl", "1")]
        return urlunsplit(("https", "www.dropbox.com", p.path, urlencode(query), ""))
    return None


def shared_type(url: str) -> Optional[str]:
    """The document type a sharing link downloads as, when the link says (Google Docs exports); else None."""
    m = DOCS_RE.match(urlsplit(url).path) if (urlsplit(url).hostname or "").lower() == "docs.google.com" else None
    return {"document": "docx", "spreadsheets": "xlsx", "presentation": "pdf"}[m.group(1)] if m else None


def confirm_url(html: str) -> Optional[str]:
    """The download address behind Google Drive's "can't scan this file for viruses" page, or None."""
    m = FORM_RE.search(html or "")
    if not m:
        return None
    action = ACTION_RE.search(m.group(0))
    if not action:
        return None
    params = []
    for tag in INPUT_RE.findall(m.group(1)):
        name, value = NAME_RE.search(tag), VALUE_RE.search(tag)
        if name:
            params.append((htmllib.unescape(name.group(1)), htmllib.unescape(value.group(1)) if value else ""))
    target = htmllib.unescape(action.group(1))
    if urlsplit(target).hostname not in ("drive.usercontent.google.com", "drive.google.com"):
        return None
    return target + ("&" if "?" in target else "?") + urlencode(params) if params else target


def needs_sign_in(final_url: Optional[str]) -> bool:
    """Whether a download ended at a sign-in page: the file is not shared publicly."""
    p = urlsplit(final_url or "")
    host = (p.hostname or "").lower()
    return host == "accounts.google.com" or (host in DROPBOX_HOSTS and p.path.startswith("/login"))
