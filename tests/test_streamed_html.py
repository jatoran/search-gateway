"""React streaming server rendering resolved before conversion (gateway/util/streamed_html.py)."""

from gateway.util.extraction import html_to_markdown
from gateway.util.streamed_html import needs_resolution, resolve_streamed_html
from v2_support import STREAMED_TABLE


def test_streamed_rows_and_cells_land_in_their_table():
    assert needs_resolution(STREAMED_TABLE)
    html, stats = resolve_streamed_html(STREAMED_TABLE)
    assert stats == {"segments": 4, "boundaries": 1, "unresolved": 0}
    assert html.count("<table") == 1 and "<template" not in html and "$RS(" not in html
    md = html_to_markdown(html)
    rows = [line.strip() for line in md.split("\n") if line.strip().startswith("|")]
    assert rows[2:] == ["| Aer Lingus | 1:1 | 1:1 |", "| Emirates Skywards | 5:4 | 1:1 |", "| Iberia Plus | 1:1 |  |"]
    assert "Loading..." not in md and md.index("Ratios change often") > md.index("Iberia Plus")
    # Resolved HTML no longer looks streamed: a second pass is a no-op.
    assert not needs_resolution(html) and resolve_streamed_html(html) == (html, {})


def test_boundary_inside_an_earlier_fallback_goes_with_it_as_in_the_browser():
    html = ('<html><body><div><!--$?--><template id="B:0"></template><div>Skeleton <!--$?--><template id="B:1">'
            "</template>inner wait<!--/$--> end</div><!--/$--><p>After</p></div>"
            '<div hidden id="S:0"><p>Real content</p></div><div hidden id="S:1"><p>Never shown</p></div>'
            '<script>$RC("B:0","S:0");$RC("B:1","S:1")</script></body></html>')
    out, stats = resolve_streamed_html(html)
    text = html_to_markdown(out)
    assert "Real content" in text and text.index("Real content") < text.index("After")
    for gone in ("Skeleton", "inner wait", "Never shown", " end"):
        assert gone not in text
    assert "<!--$-->" in out and "<!--$?-->" not in out


def test_csp_instruction_templates_and_a_missing_boundary():
    html = ('<html><body><div><template id="P:0"></template></div>'
            '<div hidden id="S:0">Segment text</div><template data-rsi="" data-sid="S:0" data-pid="P:0"></template>'
            '<p><!--$?--><template id="B:1"></template>wait<!--/$--></p>'
            '<div hidden id="S:1">Boundary text</div><template data-rci="" data-bid="B:1" data-sid="S:1"></template>'
            '<div hidden id="S:2">Orphan text</div><script>$RC("B:9","S:2")</script></body></html>')
    out, stats = resolve_streamed_html(html)
    text = html_to_markdown(out)
    assert stats == {"segments": 1, "boundaries": 1, "unresolved": 1}
    assert "Segment text" in text and "Boundary text" in text and "wait" not in text
    assert "Orphan text" not in text    # its boundary is gone: the browser drops it too


def test_pages_that_were_not_streamed_are_untouched():
    plain = "<html><body><p>Nothing streamed here.</p></body></html>"
    assert resolve_streamed_html(plain) == (plain, {})
    # An article about React quoting the runtime, with an element whose id happens to look like a segment's.
    article = ('<html><body><h2 id="S:1">How streaming works</h2>'
               '<pre><code>$RC("B:0","S:0")</code></pre></body></html>')
    assert needs_resolution(article)
    assert resolve_streamed_html(article) == (article, {"segments": 0, "boundaries": 0, "unresolved": 0})
