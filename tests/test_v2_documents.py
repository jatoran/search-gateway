"""v2 documents: Excel, CSV and Word to Markdown; detection; refusals; page attachments and following them."""
import io
import zipfile
from datetime import datetime

import docx
import openpyxl

from gateway.v2.documents import convert, detect, markdown_to_plain, table_markdown, zip_type
from v2_support import ARTICLE, _extract, env  # noqa: F401

XLSX_CT = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DOCX_CT = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def make_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Bids"
    ws.append(["Bid", "Due", "Amount", None])
    ws.append(["RFP 26-04 Chromebooks", datetime(2026, 11, 3), 125000.0, None])
    ws.append(["RFP 26-05 Standing desks | 30 bay", datetime(2026, 11, 10, 14, 30), 48000.5, None])
    other = wb.create_sheet("Notes")
    other.append(["Pre-bid meeting on Oct 28"])
    wb.properties.title = "Open bids"
    wb.properties.created = datetime(2026, 10, 1, 9, 0)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def make_docx() -> bytes:
    d = docx.Document()
    d.core_properties.title = "Board minutes"
    d.core_properties.created = datetime(2026, 10, 15, 18, 0)
    d.add_heading("Regular meeting", level=1)
    d.add_paragraph("The board approved the technology plan.")
    d.add_paragraph("Purchase 120 Chromebooks", style="List Bullet")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text = "Item", "Vote"
    t.cell(1, 0).text, t.cell(1, 1).text = "Bond resolution", "5-0"
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def test_detection():
    assert detect(XLSX_CT, "https://x.org/a", b"PK\x03\x04") == "xlsx"
    assert detect("application/octet-stream", "https://x.org/bids.xls", b"\xd0\xcf\x11\xe0") == "xls"
    assert detect("text/csv; charset=utf-8", "https://x.org/data", b"") == "csv"
    assert detect("application/msword", "https://x.org/a.doc", b"\xd0\xcf\x11\xe0") == "doc"
    assert zip_type(make_docx()) == "docx" and zip_type(make_xlsx()) == "xlsx"


def test_xlsx_and_docx_conversion():
    x = convert("xlsx", make_xlsx())
    assert x.error is None and x.title == "Open bids" and x.created.startswith("2026-10-01")
    assert "## Sheet: Bids" in x.markdown and "| RFP 26-04 Chromebooks | 2026-11-03 | 125000 |" in x.markdown
    assert "Standing desks \\| 30 bay" in x.markdown and "2026-11-10 14:30:00" in x.markdown
    assert x.info["sheets"] == [{"name": "Bids", "rows": 3}, {"name": "Notes", "rows": 1}]
    w = convert("docx", make_docx())
    assert w.markdown.splitlines()[0] == "## Regular meeting" and "- Purchase 120 Chromebooks" in w.markdown
    assert "| Bond resolution | 5-0 |" in w.markdown and w.info == {"paragraphs": 3, "tables": 1}


def test_csv_sniffing_truncation_and_plain_text():
    text = "district;amount\nPlain Local;40000000\nNorth Canton;12000000\n"
    c = convert("csv", text=text, max_rows=2)
    assert c.markdown.startswith("| district | amount |") and "North Canton" not in c.markdown
    assert c.info["sheets"][0]["truncated"] and c.warnings == ["sheet_truncated:data"]
    assert markdown_to_plain(table_markdown([["a", "b|c"], ["1", "2"]])) == "a\tb|c\n1\t2"


def test_extract_documents_end_to_end(env):
    env["fetcher"].pages.update({
        "https://dist.example.org/bids.xlsx": (200, make_xlsx(), {"content-type": XLSX_CT}),
        "https://dist.example.org/minutes": (200, make_docx(), {"content-type": "application/octet-stream"}),
        "https://dist.example.org/bad.xlsx": (200, b"PK\x03\x04garbage", {"content-type": XLSX_CT}),
        "https://dist.example.org/deck.pptx": (200, _pptx(), {"content-type": "application/octet-stream"}),
    })
    items = {it["url"].rsplit("/", 1)[1]: it for it in _extract(env, [
        "https://dist.example.org/bids.xlsx", "https://dist.example.org/minutes", "https://dist.example.org/bad.xlsx",
        "https://dist.example.org/deck.pptx"])["items"]}
    x = items["bids.xlsx"]
    assert x["status"] == "ok" and x["content_mode"] == "document" and x["document"]["type"] == "xlsx"
    assert x["title"] == "Open bids" and x["dates"]["published"]["source"] == "document_metadata"
    assert items["minutes"]["document"] == {"type": "docx", "paragraphs": 3, "tables": 1}
    assert items["bad.xlsx"]["error"]["code"] == "document_unreadable"
    assert items["deck.pptx"]["error"]["code"] == "unsupported_content"
    text = _extract(env, ["https://dist.example.org/bids.xlsx"], format="text")["items"][0]
    assert "RFP 26-04 Chromebooks\t2026-11-03\t125000" in text["content"] and text["cache"]["hit"]


def _pptx() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("ppt/presentation.xml", "<p/>")
    return buf.getvalue()


def test_attachments_listed_and_followed(env):
    page = ARTICLE.replace("</article>", "<p><a href='/files/rfp-26-04.xlsx'>RFP 26-04 bid sheet</a> and "
                                         "<a href='/files/agenda.pdf'>Agenda</a></p></article>"
                                         "<footer><a href='/files/privacy.pdf'>Privacy</a></footer>")
    env["fetcher"].pages["https://dist.example.org/board"] = (200, page)
    env["fetcher"].pages["https://dist.example.org/files/rfp-26-04.xlsx"] = (200, make_xlsx(), {"content-type": XLSX_CT})
    item = _extract(env, ["https://dist.example.org/board"])["items"][0]
    assert [(a["type"], a["text"]) for a in item["attachments"]] == [("xlsx", "RFP 26-04 bid sheet"), ("pdf", "Agenda")]
    followed = _extract(env, ["https://dist.example.org/board"], follow_attachments=2, attachment_match="rfp|bid")
    atts = followed["items"][0]["attachments"]
    assert atts[0]["item"]["status"] == "ok" and "Chromebooks" in atts[0]["item"]["content"]
    assert "item" not in atts[1]  # the agenda did not match
