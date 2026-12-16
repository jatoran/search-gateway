"""arXiv adapter. Its API answers plain HTTP with a 301 and an empty body, so it must be called over HTTPS."""
import asyncio

import httpx
import respx

from gateway.adapters.arxiv import ArxivAdapter
from gateway.models.models import SearchRequestModel

FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2601.00001v1</id>
    <published>2026-01-01T00:00:00Z</published>
    <updated>2026-01-02T00:00:00Z</updated>
    <title>A paper about heat pumps</title>
    <summary>It measures them.</summary>
    <author><name>Jane Doe</name></author>
    <link href="http://arxiv.org/abs/2601.00001v1" rel="alternate" type="text/html"/>
  </entry>
</feed>"""


def test_search_is_sent_over_https_and_parsed():
    with respx.mock(assert_all_called=True) as mock:
        mock.get(url__startswith="https://export.arxiv.org/api/query").mock(return_value=httpx.Response(200, text=FEED))
        results = asyncio.run(ArxivAdapter().search(SearchRequestModel(query="heat pumps", operation="search:academic")))
    assert [r.title for r in results] == ["A paper about heat pumps"]
    assert "2601.00001" in results[0].url
