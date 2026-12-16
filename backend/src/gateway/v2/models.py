"""Request and response models for the v2 API (docs/design/07_V2_API.md)."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from gateway.v2 import urls as url_tools

MAX_URLS = 20


def http_urls(urls: List[str]) -> List[str]:
    out = []
    for u in urls:
        u = (u or "").strip()
        if not (u.lower().startswith("http://") or u.lower().startswith("https://")):
            raise ValueError(f"not an http(s) URL: {u[:200]}")
        if not url_tools.host(u):   # unparseable ("https://[x]/", a port that is no number) or without a host
            raise ValueError(f"not a valid URL: {u[:200]}")
        out.append(u)
    return out


class V2SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)
    kind: Literal["auto", "web", "news", "academic"] = Field(
        "auto", description="auto: route by intent (site: and the client's purpose); otherwise force a source family")
    max_results: int = Field(10, ge=1, le=50)
    include_domains: Optional[List[str]] = Field(None, description="Restrict to these domains: Keenable searches each one, DuckDuckGo gets them as one site: group, "
                                                       "Tavily and NewsAPI take them natively; every engine's results are filtered to them")
    exclude_domains: Optional[List[str]] = None
    freshness_days: Optional[int] = Field(None, ge=1, le=3650)
    lang: Optional[str] = None
    country: Optional[str] = None
    purpose: Optional[str] = Field(None, max_length=1000, description="Overrides the client's configured purpose for intent routing")
    route: Optional[bool] = Field(None, description="Override the client's intent-routing setting")
    force: bool = Field(False, description="Search even when the router judges the query unanswerable")
    providers: Optional[List[str]] = Field(None, description="Explicit provider chain (advanced); bypasses routing")
    merge: bool = Field(False, description="Ask several engines together and fuse their rankings instead of stopping "
                                           "at the first engine with results (recall first: saved searches, "
                                           "monitoring); the engines are the kind's merge set, or providers when given")
    page_dates: bool = Field(False, description="Date results the engine left undated from their pages (static fetch, "
                                                "page cache) and apply freshness_days to those dates too")
    stream: Optional[str] = Field(None, description="Seen stream name: results get first_seen_at and new")
    since: Optional[int] = Field(None, ge=0, description="Stream cursor (unix ms) from an earlier response; results "
                                                         "first seen after it are new")
    only_new: bool = Field(False, description="With stream: return only new results")
    use_proxy: Optional[bool] = None

    @field_validator("stream")
    @classmethod
    def _stream_name(cls, v: Optional[str]) -> Optional[str]:
        return stream_name(v)


def stream_name(v: Optional[str]) -> Optional[str]:
    if v is not None and not re.match(r"^[A-Za-z0-9][A-Za-z0-9._:/\-]{0,199}$", v):
        raise ValueError("stream: 1-200 characters from A-Z a-z 0-9 . _ : / -, starting with a letter or digit")
    return v


class V2DiscoverRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=4000, description="A listing page, a feed, a sitemap, or a site")
    mode: Literal["items", "map"] = Field("items", description="items: what the page lists; map: the site's URLs")
    sources: Optional[List[Literal["feed", "page", "sitemap"]]] = Field(
        None, description="items mode: where to look (default feed and page; sitemap for a site's home page)")
    max_items: int = Field(100, ge=1, le=5000)
    match: Optional[str] = Field(None, max_length=300, description="Regular expression the item URLs must match")
    same_site: bool = Field(True, description="Keep only URLs on the same site (feed items are always kept)")
    freshness_days: Optional[int] = Field(None, ge=1, le=3650, description="Drop items dated older than this")
    max_age_s: Optional[int] = Field(None, ge=0, description="Oldest cached page, feed or sitemap accepted")
    max_fetches: Optional[int] = Field(None, ge=1, le=200, description="Fetch budget (default 12 items, 20 map)")
    max_depth: int = Field(2, ge=1, le=5, description="map mode: crawl depth when sitemaps fall short")
    crawl: bool = Field(True, description="map mode: crawl links when sitemaps give fewer URLs than max_items")
    render: Literal["auto", "never", "always"] = "auto"
    model: Literal["auto", "never"] = Field("auto", description="auto: a decision model settles ambiguous listings")
    decode_google_news: bool = Field(False, description="Replace Google News links with publisher URLs (shared daily budget)")
    stream: Optional[str] = None
    since: Optional[int] = Field(None, ge=0)
    only_new: bool = False
    use_proxy: Optional[bool] = None

    @field_validator("url")
    @classmethod
    def _http(cls, v: str) -> str:
        return http_urls([v])[0]

    @field_validator("match")
    @classmethod
    def _regex(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            try:
                re.compile(v)
            except re.error as e:
                raise ValueError(f"match is not a valid regular expression: {e}")
        return v

    @field_validator("stream")
    @classmethod
    def _stream_name(cls, v: Optional[str]) -> Optional[str]:
        return stream_name(v)


class V2ResolveRequest(BaseModel):
    urls: List[str] = Field(..., min_length=1, max_length=50,
                            description="Google News article links (decoded within the shared daily budget) or any "
                                        "URL whose redirects should be followed (at most 20 of those)")
    use_proxy: Optional[bool] = None

    @field_validator("urls")
    @classmethod
    def _http_only(cls, v: List[str]) -> List[str]:
        return http_urls(v)


class V2ExtractRequest(BaseModel):
    urls: List[str] = Field(..., min_length=1, max_length=MAX_URLS)
    mode: Literal["auto", "article", "full", "compact"] = Field(
        "auto", description="auto: main content, or the full page when main-content extraction kept too little")
    format: Literal["markdown", "text"] = "markdown"
    render: Literal["auto", "never", "always"] = Field("auto", description="auto: a browser only for JavaScript-only or blocked pages")
    max_age_s: Optional[int] = Field(None, ge=0, description="Oldest cached page accepted (default V2_CACHE_TTL_S, 300 s); "
                                                             "0 asks the origin (a conditional request when the page has validators)")
    gate: Literal["auto", "always", "off"] = Field("auto", description="Page-state model: auto runs it on short or suspicious pages only")
    paid_fallback: Optional[bool] = Field(None, description="Allow Tavily/Jina after the local tiers fail (default: client setting)")
    max_chars: Optional[int] = Field(None, ge=200, description="Truncate content to this many characters")
    purpose: Optional[str] = Field(None, max_length=1000, description="Steers compact mode; default is the client's purpose")
    ocr: bool = Field(True, description="Transcribe PDF pages that have no text layer with a vision model")
    respect_robots: bool = False
    use_proxy: Optional[bool] = Field(None, description="Send the static fetch through the gateway's egress proxy")
    follow_attachments: int = Field(0, ge=0, le=10, description="Also extract the first N documents each page links "
                                                                "to (PDF, Word, Excel, CSV), nested under attachments")
    attachment_match: Optional[str] = Field(None, max_length=300, description="Only follow attachments whose URL or "
                                                                              "link text matches this regular expression")
    schema_: Optional[Dict[str, Any]] = Field(None, alias="schema", description="JSON Schema of fields to answer from "
                                                                                "each page; results under data")
    instructions: Optional[str] = Field(None, max_length=2000, description="Guidance for the fields (what counts, what not)")
    schema_model: Optional[str] = Field(None, max_length=200, description="Model for the fields (default V2_FIELDS_MODEL)")
    field_evidence: bool = Field(False, description="Also give each list item's fields their own evidence (data.evidence "
                                                    "by field path, e.g. bonds[0].amount): the passage stating the value")
    archive: bool = Field(False, description="Keep a snapshot of each ok page in this client's history when its content "
                                             "changed (item.snapshot has the id)")
    archive_days: Optional[int] = Field(None, ge=1, le=3650, description="How long a snapshot lives after the last "
                                                                       "request that saw it (default V2_SNAPSHOT_DEFAULT_DAYS)")

    model_config = {"populate_by_name": True}

    @field_validator("urls")
    @classmethod
    def _http_only(cls, v: List[str]) -> List[str]:
        return http_urls(v)

    @field_validator("schema_")
    @classmethod
    def _schema(cls, v: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        return valid_fields_schema(v)

    @field_validator("attachment_match")
    @classmethod
    def _regex(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            try:
                re.compile(v)
            except re.error as e:
                raise ValueError(f"attachment_match is not a valid regular expression: {e}")
        return v


class V2MonitorRequest(BaseModel):
    urls: List[str] = Field(..., min_length=1, max_length=MAX_URLS)
    max_age_s: Optional[int] = Field(None, ge=0, description="Oldest cached page accepted (default V2_CACHE_TTL_S, 300 s)")
    include_content: bool = Field(False, description="Also return the page content (mode auto, or full with mode full)")
    mode: Literal["article", "full"] = Field("article", description="What a page's content_hash covers: its main "
                                             "content (article), or the whole page without navigation, header and "
                                             "footer (full), so a listing's items and sidebars count")
    format: Literal["markdown", "text"] = "markdown"
    render: Literal["auto", "never", "always"] = "auto"
    paid_fallback: Optional[bool] = None
    use_proxy: Optional[bool] = None
    schema_: Optional[Dict[str, Any]] = Field(None, alias="schema", description="Watch these fields (JSON Schema) "
                                                                                "instead of the built-in product fields")
    instructions: Optional[str] = Field(None, max_length=2000)
    schema_model: Optional[str] = Field(None, max_length=200)
    field_evidence: bool = Field(False, description="Also give each list item's fields their own evidence")
    archive: bool = Field(False, description="Keep a snapshot of each ok page when its content changed")
    archive_days: Optional[int] = Field(None, ge=1, le=3650)

    model_config = {"populate_by_name": True}

    @field_validator("urls")
    @classmethod
    def _http_only(cls, v: List[str]) -> List[str]:
        return http_urls(v)

    @field_validator("schema_")
    @classmethod
    def _schema(cls, v: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        return valid_fields_schema(v)


JOB_KINDS = ("extract", "monitor", "search", "discover")
JOB_REQUEST_MODELS = {"extract": V2ExtractRequest, "monitor": V2MonitorRequest, "search": V2SearchRequest,
                      "discover": V2DiscoverRequest}


class V2JobRequest(BaseModel):
    kind: Literal["extract", "monitor", "search", "discover"]
    urls: Optional[List[str]] = Field(None, description="extract and monitor: the URLs (at most V2_JOBS_MAX_ITEMS)")
    requests: Optional[List[Dict[str, Any]]] = Field(
        None, description="search and discover: one request body per item, as for the endpoint")
    params: Dict[str, Any] = Field(default_factory=dict, description="extract and monitor: the endpoint's options for "
                                   "every URL; search and discover: defaults under each request")
    label: Optional[str] = Field(None, max_length=200, description="Free text shown when listing jobs")

    @field_validator("urls")
    @classmethod
    def _http_only(cls, v: Optional[List[str]]) -> Optional[List[str]]:
        return http_urls(v) if v is not None else v

    @model_validator(mode="after")
    def _shape(self) -> "V2JobRequest":
        by_url = self.kind in ("extract", "monitor")
        if by_url and (not self.urls or self.requests is not None):
            raise ValueError(f"a {self.kind} job takes urls (and params), not requests")
        if not by_url and (not self.requests or self.urls is not None):
            raise ValueError(f"a {self.kind} job takes requests (and optional params), not urls")
        if by_url and "urls" in self.params:
            raise ValueError("params must not contain urls")
        return self


def valid_fields_schema(v: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if v is None:
        return v
    from gateway.v2.fields import SchemaError, check_schema
    try:
        check_schema(v)
    except SchemaError as e:
        raise ValueError(str(e))
    return v
