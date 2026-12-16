"""File-sharing links (Google Drive, Docs, Dropbox) read as the files they share: download addresses, Drive's
virus-scan confirmation, files that are not public, viewers never read as the file, and sharing links listed as a
page's attachments."""
import pymupdf

from gateway.v2 import filehosts
from gateway.v2.links import attachments
from v2_support import H, FakeKeenable, env  # noqa: F401

DRIVE = "https://drive.google.com/file/d/1HUkddD4rkfKBcf5jxHE5Clk1YCp1faf1/view?usp=sharing"
DOWNLOAD = "https://drive.google.com/uc?export=download&id=1HUkddD4rkfKBcf5jxHE5Clk1YCp1faf1"
VIEWER = ("<html><head><title>RFQ_2026_Office_Standing_Desks.pdf - Google Drive</title></head><body>"
          "<div>RFQ_2026_Office_Standing_Desks.pdf File Download Ctrl+D Details Print</div></body></html>")


def pdf(text: str) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    y = 72
    for line in text.split("\n"):
        page.insert_text((72, y), line)
        y += 16
    return doc.tobytes()


RFQ = pdf("Riverside Local School District\nRequest for Quotations: Office Standing Desks 2026\n"
          "Quotations are due November 14, 2026 at 2:00 PM.\nThe district will purchase 40 standing desks for "
          "classrooms at the high school and middle school campuses this winter.")


def test_direct_urls():
    fid = "1HUkddD4rkfKBcf5jxHE5Clk1YCp1faf1"
    assert filehosts.direct_url(DRIVE) == DOWNLOAD
    assert filehosts.direct_url(f"http://drive.google.com/file/d/{fid}/view?usp=drive_link") == DOWNLOAD
    assert filehosts.direct_url(f"https://drive.google.com/open?id={fid}") == DOWNLOAD
    assert filehosts.direct_url(f"https://drive.google.com/uc?id={fid}&export=download") == DOWNLOAD
    assert filehosts.direct_url(f"https://docs.google.com/document/d/{fid}/edit?usp=sharing") == \
        f"https://docs.google.com/document/d/{fid}/export?format=docx"
    assert filehosts.direct_url(f"https://docs.google.com/spreadsheets/d/{fid}/edit#gid=0") == \
        f"https://docs.google.com/spreadsheets/d/{fid}/export?format=xlsx"
    assert filehosts.direct_url(f"https://docs.google.com/presentation/d/{fid}/pub") == \
        f"https://docs.google.com/presentation/d/{fid}/export/pdf"
    assert filehosts.direct_url("https://www.dropbox.com/scl/fi/abc123/bid.pdf?rlkey=xyz&dl=0") == \
        "https://www.dropbox.com/scl/fi/abc123/bid.pdf?rlkey=xyz&dl=1"
    for other in ("https://drive.google.com/drive/folders/1HUkddD4rkfKBcf5jxHE5Clk1YCp1faf1",
                  "https://docs.google.com/forms/d/e/1FAIpQLSf/viewform", "https://www.ccsd15.net/bids",
                  "https://www.dropbox.com/home", "not a url"):
        assert filehosts.direct_url(other) is None, other
    assert filehosts.shared_type(f"https://docs.google.com/spreadsheets/d/{fid}/edit") == "xlsx"
    assert filehosts.shared_type(DRIVE) is None


def test_virus_scan_confirmation_and_sign_in():
    page = ('<html><body><p>Google Drive can\'t scan this file for viruses.</p>'
            '<form id="download-form" action="https://drive.usercontent.google.com/download" method="get">'
            '<input type="submit" value="Download anyway"/>'
            '<input type="hidden" name="id" value="1HUkddD4rkfKBcf5jxHE5Clk1YCp1faf1">'
            '<input type="hidden" name="export" value="download">'
            '<input type="hidden" name="confirm" value="t">'
            '<input type="hidden" name="uuid" value="a1&amp;b2"></form></body></html>')
    assert filehosts.confirm_url(page) == ("https://drive.usercontent.google.com/download?"
                                           "id=1HUkddD4rkfKBcf5jxHE5Clk1YCp1faf1&export=download&confirm=t&uuid=a1%26b2")
    assert filehosts.confirm_url(page.replace("drive.usercontent.google.com", "evil.example.com")) is None
    assert filehosts.confirm_url(VIEWER) is None
    assert filehosts.needs_sign_in("https://accounts.google.com/v3/signin/identifier?continue=x")
    assert not filehosts.needs_sign_in("https://drive.usercontent.google.com/download?id=x")


def test_a_drive_link_is_read_as_its_file_and_never_as_its_viewer(env):
    env["fetcher"].pages[DRIVE] = (200, VIEWER)              # must never be fetched
    env["fetcher"].pages[DOWNLOAD] = (200, RFQ, {"content-type": "application/octet-stream",
                                                 "_final_url": "https://drive.usercontent.google.com/download?id=x"})
    env["fakes"]["keenable"] = FakeKeenable(fetch_content=VIEWER)
    r = env["client"].post("/v2/extract", headers=H, json={"urls": [DRIVE], "include_content": True})
    item = r.json()["items"][0]
    assert item["status"] == "ok" and item["content_mode"] == "pdf" and item["url"] == DRIVE
    assert "Office Standing Desks 2026" in item["content"]
    assert item["attempts"][0]["download_url"] == DOWNLOAD
    assert env["fetcher"].calls == [DOWNLOAD] and env["fakes"]["keenable"].fetches == []


def test_large_drive_files_follow_the_scan_warning(env):
    confirm = ("https://drive.usercontent.google.com/download?id=1HUkddD4rkfKBcf5jxHE5Clk1YCp1faf1"
               "&export=download&confirm=t")
    env["fetcher"].pages[DOWNLOAD] = (200, '<html><form id="download-form" action="https://drive.usercontent.google.com'
                                           '/download"><input type="hidden" name="id" value="1HUkddD4rkfKBcf5jxHE5Clk1Y'
                                           'Cp1faf1"><input type="hidden" name="export" value="download"><input '
                                           'type="hidden" name="confirm" value="t"></form></html>')
    env["fetcher"].pages[confirm] = (200, RFQ, {"content-type": "application/pdf"})
    item = env["client"].post("/v2/extract", headers=H, json={"urls": [DRIVE]}).json()["items"][0]
    assert item["status"] == "ok" and item["content_mode"] == "pdf" and env["fetcher"].calls == [DOWNLOAD, confirm]


def test_private_files_and_viewer_pages_are_failures_not_content(env):
    env["fakes"]["keenable"] = FakeKeenable(fetch_content=VIEWER)
    env["fetcher"].pages[DOWNLOAD] = (200, "<html><title>Sign in - Google Accounts</title></html>",
                                      {"_final_url": "https://accounts.google.com/v3/signin/identifier?continue=x"})
    item = env["client"].post("/v2/extract", headers=H, json={"urls": [DRIVE]}).json()["items"][0]
    assert item["status"] == "blocked" and item["error"]["code"] == "sign_in_required"

    other = "https://drive.google.com/file/d/1MSBQLEbrxwdDtNg4qG4UvmOUjkXlUAcu/view"
    env["fetcher"].pages["https://drive.google.com/uc?export=download&id=1MSBQLEbrxwdDtNg4qG4UvmOUjkXlUAcu"] = (200, VIEWER)
    item = env["client"].post("/v2/extract", headers=H, json={"urls": [other]}).json()["items"][0]
    assert item["status"] == "error" and item["error"]["code"] == "file_unavailable"

    gone = "https://drive.google.com/file/d/1_Y5aF1Mwg94N3nbI357oRuaMS3Q7K_Pn/view"
    item = env["client"].post("/v2/extract", headers=H, json={"urls": [gone]}).json()["items"][0]
    assert item["status"] == "error" and item["error"]["code"] == "file_unavailable"
    assert env["fakes"]["keenable"].fetches == []


def test_sharing_links_are_attachments():
    html = ("<html><body><main><h1>Bids</h1><ul>"
            f'<li><a href="{DRIVE}">RFQ for Office Standing Desks 2026</a></li>'
            '<li><a href="https://docs.google.com/spreadsheets/d/1MSBQLEbrxwdDtNg4qG4UvmOUjkXlUAcu/edit">Bid tab</a></li>'
            '<li><a href="https://docs.google.com/forms/d/e/1FAIpQLSf/viewform">Vendor form</a></li>'
            '<li><a href="/files/rfp.pdf">Roof RFP</a></li></ul></main></body></html>')
    got = attachments(html, "https://www.westcler.org/bids")
    assert [(a["text"], a["type"]) for a in got] == [("RFQ for Office Standing Desks 2026", "unknown"),
                                                     ("Bid tab", "xlsx"), ("Roof RFP", "pdf")]
