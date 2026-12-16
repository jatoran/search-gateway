"""Shared fixtures and fakes for the v2 tests.

Upstreams are faked at the seams v2 owns: the static fetcher (``set_fetcher``), the LLM gateway client
(``set_llm``) and the provider registry.
"""
import pytest
from fastapi.testclient import TestClient

from gateway.config.registry import ProviderRegistry
from gateway.models.models import ExtractResult, SearchResult
from gateway.storage import storage
from gateway.v2 import extract as v2_extract
from gateway.v2.fetcher import FetchResult, set_fetcher
from gateway.v2.llm import LLMResult, set_llm
from gateway.v2.settings import reset_settings

ARTICLE = """<html><head><title>District approves $40M bond</title>
<meta property="og:site_name" content="Local News"></head><body>
<nav><a href="/">Home</a><a href="/news">News</a><a href="/sports">Sports</a></nav>
<article><h1>District approves $40M bond</h1>
<p>The Springfield school board voted 5-2 on Tuesday to place a $40 million technology bond on the November ballot.</p>
<p>The measure would fund new laptops, standing desks and network upgrades across all twelve schools in the district.</p>
<p>Superintendent Jane Doe said the plan replaces devices purchased in 2019 that are reaching the end of their life.</p>
<p>Voters rejected a similar measure in 2024 by fewer than three hundred votes, according to county election records.</p>
<p>A public hearing is scheduled for next month at the district office, and the full proposal is posted online.</p>
</article><footer>Copyright Local News</footer></body></html>"""

PRODUCT = """<html><head><title>Standing Desk</title>
<script type="application/ld+json">{"@context":"https://schema.org","@type":"Product","name":"30 Inch Standing Desk",
"sku":"NWD30","brand":{"@type":"Brand","name":"Northway"},
"offers":{"@type":"Offer","price":"%s","priceCurrency":"USD","availability":"https://schema.org/InStock"}}</script>
</head><body><h1>30 Inch Standing Desk</h1><div>SKU: NWD30</div><div>In stock</div>
<p>Raises and lowers with two quiet motors and keeps four height presets, with a steel frame and cable management.</p>
<p>Built for classrooms, the desk rolls on four casters and ships fully assembled with a five year warranty.</p>
</body></html>"""

CHALLENGE = """<html><head><title>Just a moment...</title></head><body>
<script src="/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1"></script><div id="challenge-form"></div>
</body></html>"""

SPA = """<html><head><title>App</title></head><body><div id="root"></div><script src="/app.js"></script></body></html>"""

NOT_FOUND = "<html><head><title>Page not found</title></head><body><h1>404</h1><p>Sorry.</p></body></html>"

LONG_MD = " ".join(["Keenable indexed copy of the page with plenty of words."] * 12)

RS_RUNTIME = ('$RS=function(a,b){a=document.getElementById(a);b=document.getElementById(b);for(a.parentNode.removeChild(a);'
              'a.firstChild;)b.parentNode.insertBefore(a.firstChild,b);b.parentNode.removeChild(b)};')

# Shaped like ThePointsGuy's transfer-partner page as React streams it: two rows arrive late, one cell by cell (the
# name in a hidden div, each value in a hidden one-cell table) and one as a whole row; a boundary's spinner holds a note.
STREAMED_TABLE = (
    "<html><head><title>Transfer partners</title></head><body><main><article><h1>Transfer partners</h1>"
    "<p>Every bank's airline and hotel partners with the ratio each transfers at, updated as programs change.</p>"
    "<p>Transferable points are worth more than any single program's points because you choose where they go.</p>"
    "<table><thead><tr><th>Partner</th><th>Amex</th><th>Chase</th></tr></thead><tbody>"
    "<tr><td>Aer Lingus</td><td>1:1</td><td>1:1</td></tr>"
    '<tr><td><template id="P:1"></template></td><template id="P:2"></template><template id="P:3"></template></tr>'
    '<template id="P:4"></template>'
    "</tbody></table>"
    '<!--$?--><template id="B:0"></template><p>Loading...</p><!--/$-->'
    "</article></main>"
    f'<div hidden id="S:1">Emirates Skywards</div><script>{RS_RUNTIME}$RS("S:1","P:1")</script>'
    '<table hidden><tr id="S:2"><td>5:4</td></tr></table><script>$RS("S:2","P:2")</script>'
    '<table hidden><tr id="S:3"><td>1:1</td></tr></table><script>$RS("S:3","P:3")</script>'
    '<table hidden><tbody id="S:4"><tr><td>Iberia Plus</td><td>1:1</td><td></td></tr></tbody></table>'
    '<script>$RS("S:4","P:4")</script>'
    '<div hidden id="S:5"><p>Ratios change often; check before you transfer.</p></div><script>$RC("B:0","S:5")</script>'
    "</body></html>"
)


# ------------------------------------------------------------------ fakes

class FakeFetcher:
    def __init__(self, pages):
        self.pages = pages      # url -> (status, html[, headers]) or callable
        self.calls = []
        self.request_headers = []

    async def fetch(self, url, *, timeout_s=None, use_proxy=False, respect_robots=False, headers=None):
        self.calls.append(url)
        self.request_headers.append(headers)
        spec = self.pages.get(url)
        if callable(spec):
            spec = spec()
        if spec is None:
            return FetchResult(url, url, None, error="ConnectionError: refused")
        if isinstance(spec, str):
            return FetchResult(url, url, None, error=spec)
        status, body, *rest = spec
        resp_headers = {"content-type": "text/html", **(rest[0] if rest else {})}
        final = resp_headers.pop("_final_url", url)     # where redirects ended
        ctype = resp_headers["content-type"]
        if isinstance(body, bytes):  # documents: PDF, office files, gzip
            return FetchResult(url, final, status, headers=resp_headers, body=body, content_type=ctype,
                               is_pdf=body[:5] == b"%PDF-")
        return FetchResult(url, final, status, headers=resp_headers, text=body, content_type=ctype)

    async def aclose(self):
        pass


class FakeLLM:
    def __init__(self, intent="entity_fact", intent_p=0.9, state="content", complete=0.9):
        self.intent, self.intent_p, self.state, self.complete = intent, intent_p, state, complete
        self.items_choice = "group1"
        self.calls = []

    def available(self):
        return True

    async def decide(self, model, state, questions, *, purpose):
        self.calls.append(purpose)
        if "items" in questions:
            return LLMResult(True, {"items": {"choice": self.items_choice, "probabilities": {self.items_choice: 0.9}}})
        if "intent" in questions:
            return LLMResult(True, {"intent": {"choice": self.intent, "probabilities": {self.intent: self.intent_p}}})
        if "state" in questions:
            return LLMResult(True, {"state": {"choice": self.state, "probabilities": {self.state: 0.95}}})
        return LLMResult(True, {"complete": {"noul": self.complete}})

    async def chat_json(self, model, messages, *, purpose, max_output_tokens=4000, thinking=None):
        self.calls.append(purpose)
        return LLMResult(True, {"drop": "1-2"})

    # Structured fields: ``fields_answer`` is a dict or a callable(user_message) -> dict, or an LLMResult to return.
    fields_answer = None
    rerank_order = None
    structured_messages: list = []
    structured_models: list = []
    structured_max_tokens: list = []

    async def chat_structured(self, model, messages, schema, *, name, purpose, max_output_tokens=4000, thinking=None):
        self.calls.append(purpose)
        self.structured_messages = self.structured_messages + [messages[-1]["content"]]
        self.structured_models = self.structured_models + [model]
        self.structured_max_tokens = self.structured_max_tokens + [max_output_tokens]
        ans = self.fields_answer(messages[-1]["content"]) if callable(self.fields_answer) else self.fields_answer
        return ans if isinstance(ans, LLMResult) else LLMResult(True, ans)

    async def rerank(self, model, query, documents, *, top_n, purpose):
        self.calls.append(purpose)
        if self.rerank_order is None:
            return LLMResult(False, error="no rerank")
        return LLMResult(True, [i for i in self.rerank_order if i < len(documents)][:top_n])

    async def transcribe_image(self, model, png, *, purpose, max_output_tokens=4000):
        return LLMResult(False, error="not used")

    async def aclose(self):
        pass


class FakeSearch:
    def __init__(self, name, results=None, error=None):
        self.name, self.results, self.error, self.calls = name, results or [], error, []

    def capabilities(self):
        return {"ops": ["search:web", "search:news"]}

    async def search(self, req, **kw):
        self.calls.append((req, kw))
        if self.error:
            raise self.error
        return [SearchResult(url=u, title=t, snippet=s, source=self.name) for u, t, s in self.results]


class FakeKeenable(FakeSearch):
    """``fetches`` records ``(url, max_age_hours)`` (a live read is 0). ``answers`` maps a ``max_age_hours`` to the
    fields of Keenable's answer (``content``, ``usage``, ``stale``) or to an exception to raise; any other read
    answers ``fetch_content`` (None: 404 not indexed)."""

    def __init__(self, results=None, fetch_content=None, title="Indexed", answers=None):
        super().__init__("keenable", results)
        self.fetch_content, self.fetches, self.title, self.answers = fetch_content, [], title, answers or {}

    async def fetch(self, url, *, live=False, max_age_hours=None, max_chars=50000):
        hours = 0 if live else max_age_hours
        self.fetches.append((url, hours))
        if hours in self.answers:
            ans = self.answers[hours]
            if isinstance(ans, BaseException):
                raise ans
            return {"url": url, "title": self.title, **ans}
        if self.fetch_content is None:
            from gateway.adapters.base import ProviderError
            raise ProviderError(404, "not indexed", provider="keenable")
        return {"url": url, "title": self.title, "content": self.fetch_content}


class FakeBrowser:
    def __init__(self, html, status=200):
        self.html, self.status, self.calls = html, status, 0

    async def extract(self, req):
        self.calls += 1
        return [ExtractResult(url=u, title="r", content="x", content_type="text/plain",
                              provider_meta={"raw": {"rendered": True, "status": self.status, "final_url": u},
                                             "html": self.html}) for u in req.urls]


class ProviderErr(Exception):
    def __init__(self, status):
        super().__init__(f"upstream {status}")
        self.status_code = status


@pytest.fixture
def env(monkeypatch, tmp_path):
    db_path = str(tmp_path / "gateway.db")
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setattr(storage, "db_conn", storage.init_db())
    monkeypatch.setenv("V2_LLM_ENABLED", "true")
    reset_settings()
    monkeypatch.setattr(v2_extract, "validate_url", lambda url: type("V", (), {"valid": True, "reason": None})())
    fakes = {}
    real_get = ProviderRegistry.get
    monkeypatch.setattr(ProviderRegistry, "get", lambda self, name: fakes[name] if name in fakes else real_get(self, name))
    llm = FakeLLM()
    set_llm(llm)
    fetcher = FakeFetcher({})
    set_fetcher(fetcher)

    from gateway.routers.api import create_app
    client = TestClient(create_app())
    yield {"client": client, "fakes": fakes, "llm": llm, "fetcher": fetcher}
    set_llm(None)
    set_fetcher(None)
    reset_settings()
    storage.db_conn.close()


H = {"X-Client-Id": "v2-test"}

class FakeTavily:
    def __init__(self, content):
        self.content, self.calls = content, 0

    async def extract(self, req, format="markdown"):
        self.calls += 1
        urls = req.urls if hasattr(req, "urls") else [req]
        return [ExtractResult(url=u, content=self.content, content_type="text/markdown") for u in urls]

def _extract(env, urls, **kw):
    r = env["client"].post("/v2/extract", headers=H, json={"urls": urls, **kw})
    assert r.status_code == 200, r.text
    return r.json()
