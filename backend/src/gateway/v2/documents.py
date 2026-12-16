"""Office documents and CSV for v2 extraction: detection and conversion to Markdown.

| Type | Library | Output |
|---|---|---|
| ``xlsx`` | openpyxl (read-only, cached values) | ``## Sheet: <name>`` and a Markdown table per sheet |
| ``xls`` | xlrd | the same |
| ``csv``, ``tsv`` | csv (dialect sniffed) | one Markdown table |
| ``docx`` | python-docx | headings, paragraphs, list items and tables in document order |

Legacy Word (``.doc``), PowerPoint and archives are detected and refused as ``unsupported_content``: no converter
here reads them reliably. Large sheets are capped (``V2_DOC_MAX_ROWS`` rows per sheet, 50 columns), with the cut
reported per sheet.
"""
from __future__ import annotations

import csv
import io
import logging
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

logger = logging.getLogger("gateway.v2.documents")

SUPPORTED = {"xlsx", "xls", "csv", "tsv", "docx"}
MAX_COLS = 50
OLE_MAGIC = b"\xd0\xcf\x11\xe0"
ZIP_MAGIC = b"PK\x03\x04"


@dataclass
class DocResult:
    markdown: str = ""
    doc_type: str = ""
    title: Optional[str] = None
    created: Optional[str] = None
    modified: Optional[str] = None
    info: Dict[str, Any] = field(default_factory=dict)   # sheets with row and column counts, tables, paragraphs
    warnings: List[str] = field(default_factory=list)
    error: Optional[str] = None


def _ext(url: str) -> str:
    m = re.search(r"\.([a-z0-9]{2,5})$", urlsplit(url or "").path.lower())
    return m.group(1) if m else ""


def detect(content_type: str, url: str, head: bytes) -> Optional[str]:
    """The document type of a binary or CSV response, from Content-Type, magic bytes, zip members and the URL."""
    ct, ext = (content_type or "").lower(), _ext(url)
    if "spreadsheetml" in ct:
        return "xlsx"
    if "wordprocessingml" in ct:
        return "docx"
    if "presentationml" in ct or "powerpoint" in ct:
        return "pptx" if "presentationml" in ct else "ppt"
    if "ms-excel" in ct:
        return "xls" if head.startswith(OLE_MAGIC) or ext == "xls" else "xlsx" if head.startswith(ZIP_MAGIC) else "xls"
    if "msword" in ct:
        return "doc"
    if "text/csv" in ct or ext == "csv":
        return "csv"
    if "tab-separated" in ct or ext == "tsv":
        return "tsv"
    if head.startswith(ZIP_MAGIC):
        return ext if ext in ("xlsx", "docx", "pptx") else "zip"
    if head.startswith(OLE_MAGIC):
        return ext if ext in ("xls", "doc", "ppt") else "ole"
    return None


def zip_type(data: bytes) -> Optional[str]:
    """Tell xlsx, docx and pptx apart by their members when the URL and Content-Type do not."""
    try:
        names = set(zipfile.ZipFile(io.BytesIO(data)).namelist())
    except zipfile.BadZipFile:
        return None
    if "xl/workbook.xml" in names:
        return "xlsx"
    if "word/document.xml" in names:
        return "docx"
    if "ppt/presentation.xml" in names:
        return "pptx"
    return "zip"


def _cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e15:
        return str(int(v))
    if isinstance(v, datetime):
        return v.isoformat(sep=" ") if (v.hour, v.minute, v.second) != (0, 0, 0) else v.date().isoformat()
    if isinstance(v, (date, dtime)):
        return v.isoformat()
    return re.sub(r"\s+", " ", str(v)).strip()


def table_markdown(rows: List[List[str]]) -> str:
    """Rows as a Markdown table; the first non-empty row is the header. Empty rows and columns are dropped."""
    rows = [r for r in rows if any(c for c in r)]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    keep = [i for i in range(width) if any(i < len(r) and r[i] for r in rows)]
    rows = [[(r[i] if i < len(r) else "").replace("|", "\\|") for i in keep] for r in rows]
    header, body = rows[0], rows[1:]
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    lines += ["| " + " | ".join(r) + " |" for r in body]
    return "\n".join(lines)


def _iso(v: Any) -> Optional[str]:
    if isinstance(v, datetime):
        return v.isoformat()
    return str(v) if v else None


def _sheets_markdown(sheets: List[tuple], max_rows: int, res: DocResult) -> None:
    parts, info = [], []
    for name, rows_iter in sheets:
        rows, cut = [], False
        for r in rows_iter:
            if len(rows) >= max_rows:
                cut = True
                break
            rows.append([_cell(c) for c in list(r)[:MAX_COLS]])
        table = table_markdown(rows)
        info.append({"name": name, "rows": len(rows), **({"truncated": True} if cut else {})})
        if cut:
            res.warnings.append(f"sheet_truncated:{name}")
        if table:
            parts.append(f"## Sheet: {name}\n\n{table}")
    res.info["sheets"] = info
    res.markdown = "\n\n".join(parts)


def convert(doc_type: str, data: bytes = b"", text: str = "", *, max_rows: int = 2000) -> DocResult:
    res = DocResult(doc_type=doc_type)
    try:
        if doc_type == "xlsx":
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            try:
                p = wb.properties
                res.title, res.created, res.modified = (p.title or None), _iso(p.created), _iso(p.modified)
                _sheets_markdown([(ws.title, ws.iter_rows(values_only=True)) for ws in wb.worksheets], max_rows, res)
            finally:
                wb.close()
        elif doc_type == "xls":
            import xlrd
            book = xlrd.open_workbook(file_contents=data)

            def rows(sh):
                for i in range(sh.nrows):
                    out = []
                    for j, c in enumerate(sh.row(i)):
                        if c.ctype == xlrd.XL_CELL_DATE:
                            try:
                                out.append(xlrd.xldate.xldate_as_datetime(c.value, book.datemode))
                                continue
                            except Exception:
                                pass
                        out.append(c.value)
                    yield out

            _sheets_markdown([(sh.name, rows(sh)) for sh in book.sheets()], max_rows, res)
        elif doc_type in ("csv", "tsv"):
            sample = text[:20000]
            try:
                dialect = csv.Sniffer().sniff(sample, delimiters="\t" if doc_type == "tsv" else ",;\t|")
            except csv.Error:
                dialect = csv.excel_tab if doc_type == "tsv" else csv.excel
            reader = csv.reader(io.StringIO(text), dialect)
            _sheets_markdown([("data", reader)], max_rows, res)
            res.markdown = re.sub(r"^## Sheet: data\n\n", "", res.markdown)
        elif doc_type == "docx":
            res.markdown = _docx_markdown(data, res)
        else:
            res.error = f"unsupported document type: {doc_type}"
    except Exception as e:  # a corrupt or encrypted file is an error item, never a failed request
        res.error = f"{doc_type} unreadable: {type(e).__name__}: {str(e)[:160]}"
        logger.info("document conversion failed", extra={"extra_fields": {"component": "v2_documents",
                                                                         "doc_type": doc_type, "error": res.error}})
    return res


def _docx_markdown(data: bytes, res: DocResult) -> str:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    d = docx.Document(io.BytesIO(data))
    cp = d.core_properties
    res.title, res.created, res.modified = (cp.title or None), _iso(cp.created), _iso(cp.modified)
    out: List[str] = []
    tables = paragraphs = 0
    for child in d.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p = Paragraph(child, d)
            text = p.text.strip()
            if not text:
                continue
            style = (p.style.name if p.style is not None else "") or ""
            m = re.match(r"Heading (\d)", style)
            if style == "Title":
                out.append(f"# {text}")
            elif m:
                out.append("#" * min(6, int(m.group(1)) + 1) + " " + text)
            elif style.startswith("List Number"):
                out.append(f"1. {text}")
            elif style.startswith("List"):
                out.append(f"- {text}")
            else:
                out.append(text)
            paragraphs += 1
        elif tag == "tbl":
            t = Table(child, d)
            rows = [[_cell(c.text) for c in r.cells][:MAX_COLS] for r in t.rows]
            md = table_markdown(rows)
            if md:
                out.append(md)
                tables += 1
    res.info.update({"paragraphs": paragraphs, "tables": tables})
    return "\n\n".join(out)


def markdown_to_plain(md: str) -> str:
    """Text output for documents: Markdown tables become tab-separated rows, headings lose their marks."""
    lines = []
    for line in (md or "").splitlines():
        if re.match(r"^\|[-|\s]+\|$", line):
            continue
        if line.startswith("|") and line.endswith("|"):
            lines.append("\t".join(c.strip().replace("\\|", "|") for c in line[1:-1].split(" | ")))
        else:
            lines.append(re.sub(r"^#{1,6}\s+", "", line))
    return "\n".join(lines)
