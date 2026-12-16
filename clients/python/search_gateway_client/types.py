"""Response shapes (docs/design/07_V2_API.md). Responses are plain dicts; these ``TypedDict``s give editors and type
checkers the field names without parsing, so a field the gateway adds later never breaks a client."""
from __future__ import annotations

from typing import Any, Dict, List, Optional, TypedDict


class Cost(TypedDict, total=False):
    usd: float
    provider_usd: float
    llm_usd: float
    llm_calls: int
    provider_units: Dict[str, float]


class Route(TypedDict, total=False):
    kind: str                   # web | news | academic
    source: str                 # providers | request | site_scope | model | default
    intent: str
    confidence: float
    model_error: str


class DateValue(TypedDict, total=False):
    value: str                  # ISO 8601: datetime, YYYY-MM-DD, or YYYY-MM
    source: str                 # json_ld | meta | microdata | time_element | url | provider | pdf_metadata | htmldate | text | http_last_modified
    confidence: str             # high | medium | low
    precision: str              # datetime | day | month
    anchored: bool              # resolved against the fetch time (relative or year-less text)


class Dates(TypedDict, total=False):
    published: DateValue
    modified: DateValue


class SearchResult(TypedDict, total=False):
    url: str
    title: Optional[str]
    snippet: Optional[str]
    published_at: Optional[str]
    date_source: str            # provider | page
    dates: Dates                # when date_source is page
    source: str                 # the engine that returned it
    site: Optional[str]
    rank: int
    provider_meta: Dict[str, Any]
    first_seen_at: str          # with a stream: when this URL first appeared in it
    new: bool                   # with a stream: first seen after the request's since cursor


class StreamView(TypedDict, total=False):
    name: str
    cursor: int                 # unix ms of this call; pass it back as since once the results are processed
    new: int
    seen_before: int
    tracked: int


class SearchResponse(TypedDict, total=False):
    success: bool
    request_id: str
    api_version: str
    client_id: str
    query: str
    kind: str
    route: Route
    provider: Optional[str]
    fallback: Optional[str]     # chain | lexical_miss
    results: List[SearchResult]
    count: int
    routing: List[Dict[str, Any]]
    cost: Cost
    latency_ms: int
    warnings: List[str]
    stream: StreamView


class DiscoverItem(TypedDict, total=False):
    url: str
    title: Optional[str]
    published_at: Optional[str]
    date_source: str            # feed | sitemap_news | sitemap_lastmod | page_time | url
    source: str                 # feed | page | sitemap | crawl
    summary: str
    publisher: str              # Google News items
    google_news_url: str        # the original link, when decoded
    google_news: str            # "undecoded" when the daily budget ran out
    first_seen_at: str
    new: bool


class DiscoverResponse(TypedDict, total=False):
    success: bool
    request_id: str
    api_version: str
    client_id: str
    url: str
    final_url: Optional[str]
    mode: str                   # items | map
    items: List[DiscoverItem]
    count: int
    sources: Dict[str, Any]
    stream: StreamView
    google_news: Dict[str, Any]
    warnings: List[str]
    error: Dict[str, Any]
    cost: Cost
    latency_ms: int


class CacheInfo(TypedDict, total=False):
    hit: bool
    age_s: Optional[int]
    revalidated: bool           # served after the origin answered 304
    content_since: int          # unix time the current content was first fetched


class FieldEvidence(TypedDict, total=False):
    quote: str                  # as the model wrote it; may be near-verbatim or stitched (a field's own: the passage)
    verified: bool
    source: str                 # page | page_title | structured_data
    passage: str                # source page: the content's own text the quote was found in (cite this)
    offsets: List[int]          # [start, end]: content[start:end] == passage (full content, before max_chars)
    exact: bool                 # the quote's words are one run of the passage's words
    value_offsets: List[int]    # a list item field's own evidence: where in content its value is written


class FieldsData(TypedDict, total=False):
    """The answer to a request's ``schema`` (structured fields)."""
    values: Dict[str, Any]      # the schema's shape; a field the page does not state is null (lists: [])
    evidence: Dict[str, FieldEvidence]  # by path: "amount", "info.date", "products[0]"; with field_evidence=True
                                        # also each list item field: "products[0].price"
    missing: List[str]          # paths left null or empty
    rejected: List[Dict[str, Any]]  # model values dropped: path, value, reason, quote
    warnings: List[str]
    source: str                 # model | structured_data | none
    model: str
    chunks: int
    fields_version: str         # the gateway's extraction rules; a new one may read an unchanged page differently
    cached: bool                # answered from the page cache, no model call
    partial: bool               # part of a long page went unanswered; not cached
    failed_chunks: int
    truncated_chunks: int
    error: str                  # model_unavailable | model_failed | no_text: values not read


class SnapshotRef(TypedDict, total=False):
    """``snapshot`` on an extract or monitor item requested with ``archive``."""
    id: str
    taken_at: int               # unix seconds
    new: bool                   # False: the content matched the current snapshot, whose life was extended
    previous_id: str            # the snapshot this version replaced
    expires_at: int
    skipped: str                # not archived: provider_copy | empty | too_large | archive_full | disk_low | archive_error


class SnapshotMeta(TypedDict, total=False):
    id: str
    url: str
    final_url: str
    content_hash: str
    previous_id: str
    kind: str                   # html | pdf | document | markdown | xml
    content_type: str
    http_status: int
    tier: str
    title: str
    published_at: str
    fetched_at: int             # when the archived copy was fetched from the origin
    fetched_at_iso: str
    taken_at: int
    last_seen_at: int           # the last request that found this same content
    expires_at: int


class Snapshot(SnapshotMeta, total=False):
    format: str                 # markdown | text | raw
    mode: str                   # full | article (HTML)
    words: int
    content: str


class ExtractItem(TypedDict, total=False):
    url: str
    final_url: Optional[str]
    status: str                 # ok | blocked | not_found | error
    http_status: Optional[int]
    tier: Optional[str]         # static | browser | keenable_index | keenable_live | tavily | jina
    cache: CacheInfo
    attempts: List[Dict[str, Any]]
    title: Optional[str]
    published_at: Optional[str]
    modified_at: Optional[str]
    dates: Dates
    author: Optional[str]
    site_name: Optional[str]
    language: Optional[str]
    structured: Dict[str, Any]
    content_mode: Optional[str]  # article | full | compact | pdf | document | xml | provider
    document: Dict[str, Any]    # type (xlsx | xls | csv | tsv | docx), sheets or paragraphs and tables
    attachments: List["Attachment"]
    data: FieldsData            # with schema
    snapshot: SnapshotRef       # with archive
    quality: Dict[str, Any]
    content_type: str
    words: int
    content: str
    truncated: bool
    pdf: Dict[str, Any]
    warnings: List[str]
    error: Dict[str, Any]
    ms: int


class Attachment(TypedDict, total=False):
    url: str
    text: Optional[str]
    type: str                   # pdf | docx | xlsx | csv | pptx | ... | unknown
    same_site: bool
    item: ExtractItem           # with follow_attachments


class ExtractResponse(TypedDict, total=False):
    success: bool
    request_id: str
    request_ids: List[str]      # set when the client split the URLs over several requests
    api_version: str
    client_id: str
    items: List[ExtractItem]
    count: int
    summary: Dict[str, Any]
    cost: Cost
    latency_ms: int


class MonitorItem(TypedDict, total=False):
    url: str
    final_url: Optional[str]
    state: str                  # ok | gone | unknown
    change: str                 # new | changed | unchanged | unknown
    fields: Dict[str, Any]      # kind product | page | schema (with schema: the answered values)
    evidence: Dict[str, FieldEvidence]  # with schema
    snapshot: SnapshotRef       # with archive
    fingerprint: str
    first_seen: int
    last_changed: int
    changed_fields: List[str]
    previous: Dict[str, Any]
    http_status: Optional[int]
    tier: Optional[str]
    cache: CacheInfo
    error: Dict[str, Any]
    warnings: List[str]
    title: Optional[str]
    content: str


class JobView(TypedDict, total=False):
    """A background job (``/v2/jobs``); times are unix seconds."""
    id: str
    kind: str                   # extract | monitor | search | discover
    label: Optional[str]
    status: str                 # queued | running | paused | done | cancelled | failed
    total: int
    done: int
    failed: int
    skipped: int
    pending: int                # not finished yet, running included
    running: int
    summary: Dict[str, Any]     # extract/monitor: the endpoint's summary, summed; search/discover: ok, failed, counts
    cost: Cost
    batches: int
    params: Dict[str, Any]
    created_at: int
    started_at: Optional[int]
    finished_at: Optional[int]
    deadline_at: int
    expires_at: Optional[int]   # when the gateway deletes it, once finished
    resume_at: int              # paused: when the client's budget resets
    error: str                  # budget_exceeded (paused), deadline_exceeded (failed)


class JobItem(TypedDict, total=False):
    index: int
    input: Any                  # the URL, or the request
    status: str                 # pending | running | done | failed | skipped
    attempts: int
    http_status: int
    result: Any                 # the endpoint's item (extract, monitor) or response body (search, discover)
    error: str


class MonitorResponse(TypedDict, total=False):
    success: bool
    request_id: str
    request_ids: List[str]
    api_version: str
    client_id: str
    items: List[MonitorItem]
    count: int
    summary: Dict[str, Any]
    cost: Cost
    latency_ms: int
