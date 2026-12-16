"""v2 configuration: process-wide settings from the environment, per-client settings from client-overrides.yaml.

Per-client block (all keys optional; every one is overridden by the same field on a request, which is where apps
should state them, normally through the client library):

    clients:
      my-app:
        v2:
          purpose: "What the app uses search and extraction for"   # sharpens query routing (E4)
          route_queries: true                                       # decision-model intent routing
          allow_paid_fallback: true                                 # Jina/Tavily after local tiers fail

How old a cached page a caller accepts is never configured here: each request sends ``max_age_s``, and requests
without it get ``V2_CACHE_TTL_S`` (5 minutes), which only absorbs duplicate retries.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_list(name: str, default: str) -> List[str]:
    raw = os.environ.get(name) or default
    return [p.strip().lower() for p in raw.split(",") if p.strip() and p.strip().lower() != "google_cse"]


def _env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class V2Settings:
    # The LLM gateway for decision models and cheap chat models (docs/design/07_V2_API.md, "Models"). Without an
    # address every model-backed step is off and v2 uses its deterministic rules.
    gg_url: str = field(default_factory=lambda: os.environ.get("GENERATIVE_GATEWAY_URL", "").strip().rstrip("/"))
    gg_project: str = field(default_factory=lambda: os.environ.get("V2_LLM_PROJECT_ID", "search-gateway"))
    gate_model: str = field(default_factory=lambda: os.environ.get("V2_GATE_MODEL", "typesafe/jev-1.13"))
    router_model: str = field(default_factory=lambda: os.environ.get("V2_ROUTER_MODEL", "typesafe/jev-1.13"))
    blocks_model: str = field(default_factory=lambda: os.environ.get("V2_BLOCKS_MODEL", "openrouter/qwen/qwen3.7-flash"))
    ocr_model: str = field(default_factory=lambda: os.environ.get("V2_OCR_MODEL", "openrouter/google/gemini-2.5-flash-lite"))
    fields_model: str = field(default_factory=lambda: os.environ.get("V2_FIELDS_MODEL", "openrouter/google/gemini-2.5-flash-lite"))
    # Asked for a piece of a page the fields model could not answer (its provider failing); also 87/87 in the eval.
    fields_fallback_model: str = field(default_factory=lambda: os.environ.get("V2_FIELDS_FALLBACK_MODEL",
                                                                              "openrouter/openai/gpt-6-luna"))
    rerank_model: str = field(default_factory=lambda: os.environ.get("V2_RERANK_MODEL", "cohere/rerank-4-fast"))
    fields_max_input_chars: int = field(default_factory=lambda: _env_int("V2_FIELDS_MAX_INPUT_CHARS", 60000))
    # List schemas read the whole page in chunks of this size (one chunk's items must fit in one answer), at most
    # V2_FIELDS_MAX_CHUNKS of them, V2_FIELDS_CONCURRENCY model calls at a time.
    fields_list_chunk_chars: int = field(default_factory=lambda: _env_int("V2_FIELDS_LIST_CHUNK_CHARS", 20000))
    fields_max_chunks: int = field(default_factory=lambda: _env_int("V2_FIELDS_MAX_CHUNKS", 60))
    fields_concurrency: int = field(default_factory=lambda: _env_int("V2_FIELDS_CONCURRENCY", 4))
    fields_max_output_tokens: int = field(default_factory=lambda: _env_int("V2_FIELDS_MAX_OUTPUT_TOKENS", 6000))
    # Answer cap for schemas with lists: a 20,000-character chunk of a dense offers page answers in about 4,500
    # tokens, and reasoning models (gpt-6-luna reasons by default) spend part of the cap before answering.
    fields_list_max_output_tokens: int = field(default_factory=lambda: _env_int("V2_FIELDS_LIST_MAX_OUTPUT_TOKENS", 16000))
    # Reasoning effort sent with field calls ("" sends none: the model's default).
    fields_thinking: str = field(default_factory=lambda: os.environ.get("V2_FIELDS_THINKING", ""))
    decision_timeout_s: float = field(default_factory=lambda: _env_float("V2_DECISION_TIMEOUT_S", 8.0))
    # Compact-mode labelling of a large listing page took 44 s in the live probe.
    chat_timeout_s: float = field(default_factory=lambda: _env_float("V2_CHAT_TIMEOUT_S", 75.0))
    llm_enabled: bool = field(default_factory=lambda: _env_bool("V2_LLM_ENABLED", True))

    # Extraction.
    fetch_timeout_s: float = field(default_factory=lambda: _env_float("V2_FETCH_TIMEOUT_S", 20.0))
    max_redirects: int = field(default_factory=lambda: _env_int("V2_MAX_REDIRECTS", 8))
    per_request_concurrency: int = field(default_factory=lambda: _env_int("V2_EXTRACT_CONCURRENCY", 4))
    per_host_concurrency: int = field(default_factory=lambda: _env_int("V2_PER_HOST_CONCURRENCY", 1))
    default_cache_ttl_s: int = field(default_factory=lambda: _env_int("V2_CACHE_TTL_S", 300))
    cache_retention_s: int = field(default_factory=lambda: _env_int("V2_CACHE_RETENTION_S", 7 * 86400))
    cache_max_bytes: int = field(default_factory=lambda: _env_int("V2_CACHE_MAX_BYTES", 256 * 1024 * 1024))
    kept_ratio_threshold: float = field(default_factory=lambda: _env_float("V2_KEPT_RATIO_THRESHOLD", 0.2))
    completeness_check_below: float = field(default_factory=lambda: _env_float("V2_COMPLETENESS_CHECK_BELOW", 0.6))
    gate_long_page_words: int = field(default_factory=lambda: _env_int("V2_GATE_LONG_PAGE_WORDS", 400))
    ocr_max_pages: int = field(default_factory=lambda: _env_int("V2_OCR_MAX_PAGES", 10))
    browser_enabled: bool = field(default_factory=lambda: _env_bool("V2_BROWSER_ENABLED", True))
    browser_timeout_ms: int = field(default_factory=lambda: _env_int("V2_BROWSER_TIMEOUT_MS", 20000))
    # After load, the browser waits for the page's own data requests to settle, at most this long.
    browser_data_wait_ms: int = field(default_factory=lambda: _env_int("V2_BROWSER_DATA_WAIT_MS", 5000))
    item_deadline_s: float = field(default_factory=lambda: _env_float("V2_ITEM_DEADLINE_S", 90.0))
    min_content_words: int = field(default_factory=lambda: _env_int("V2_MIN_CONTENT_WORDS", 50))
    doc_max_rows: int = field(default_factory=lambda: _env_int("V2_DOC_MAX_ROWS", 2000))

    # Seen streams and discovery.
    stream_idle_days: int = field(default_factory=lambda: _env_int("V2_STREAM_IDLE_DAYS", 90))
    stream_item_days: int = field(default_factory=lambda: _env_int("V2_STREAM_ITEM_DAYS", 180))
    discover_fetch_budget: int = field(default_factory=lambda: _env_int("V2_DISCOVER_FETCH_BUDGET", 12))
    # One budget for the one public address every client decodes from (gnews.py).
    gnews_daily_decodes: int = field(default_factory=lambda: _env_int("V2_GNEWS_DAILY_DECODES", 600))
    gnews_interval_s: float = field(default_factory=lambda: _env_float("V2_GNEWS_INTERVAL_S", 1.0))

    # Background jobs (jobs.py). The database sits beside the gateway's unless V2_JOBS_DB_PATH says otherwise.
    jobs_db_path: str = field(default_factory=lambda: os.environ.get("V2_JOBS_DB_PATH", ""))
    jobs_workers: int = field(default_factory=lambda: _env_int("V2_JOBS_WORKERS", 4))
    # Batches one client may run at once; 0 means one fewer than the workers, so another app's job starts at once.
    jobs_per_client_workers: int = field(default_factory=lambda: _env_int("V2_JOBS_PER_CLIENT_WORKERS", 0))
    jobs_batch_urls: int = field(default_factory=lambda: _env_int("V2_JOBS_BATCH_URLS", 5))
    jobs_max_items: int = field(default_factory=lambda: _env_int("V2_JOBS_MAX_ITEMS", 5000))
    jobs_max_active: int = field(default_factory=lambda: _env_int("V2_JOBS_MAX_ACTIVE", 10))
    jobs_max_runtime_s: int = field(default_factory=lambda: _env_int("V2_JOBS_MAX_RUNTIME_S", 86400))
    jobs_retention_s: int = field(default_factory=lambda: _env_int("V2_JOBS_RETENTION_S", 86400))
    jobs_max_bytes: int = field(default_factory=lambda: _env_int("V2_JOBS_MAX_BYTES", 512 * 1024 * 1024))
    jobs_item_attempts: int = field(default_factory=lambda: _env_int("V2_JOBS_ITEM_ATTEMPTS", 3))

    # Snapshots (snapshots.py): per-client page history kept on change.
    snapshots_db_path: str = field(default_factory=lambda: os.environ.get("V2_SNAPSHOTS_DB_PATH", ""))
    snapshot_default_days: int = field(default_factory=lambda: _env_int("V2_SNAPSHOT_DEFAULT_DAYS", 90))
    snapshots_max_bytes: int = field(default_factory=lambda: _env_int("V2_SNAPSHOTS_MAX_BYTES", 1024 * 1024 * 1024))
    snapshots_min_free_bytes: int = field(default_factory=lambda: _env_int("V2_SNAPSHOTS_MIN_FREE_BYTES",
                                                                           2 * 1024 * 1024 * 1024))
    snapshot_max_body_bytes: int = field(default_factory=lambda: _env_int("V2_SNAPSHOT_MAX_BODY_BYTES", 10 * 1024 * 1024))

    # Search. Chains are ordered provider lists; Google CSE is never allowed in v2.
    brave_fallback: bool = field(default_factory=lambda: _env_bool("V2_BRAVE_FALLBACK", True))
    route_queries_default: bool = field(default_factory=lambda: _env_bool("V2_ROUTE_QUERIES", True))
    unanswerable_min_p: float = field(default_factory=lambda: _env_float("V2_UNANSWERABLE_MIN_P", 0.7))
    web_chain: List[str] = field(default_factory=lambda: _env_list("V2_WEB_SEARCH_CHAIN", "keenable,brave,tavily,duckduckgo,jina"))
    news_chain: List[str] = field(default_factory=lambda: _env_list("V2_NEWS_SEARCH_CHAIN", "keenable,gnews,newsapi,brave,duckduckgo"))
    academic_chain: List[str] = field(default_factory=lambda: _env_list("V2_ACADEMIC_SEARCH_CHAIN", "openalex,semantic_scholar,arxiv,keenable"))
    paid_extract_chain: List[str] = field(default_factory=lambda: _env_list("V2_PAID_EXTRACT_CHAIN", "tavily,jina"))
    # Engines a ``merge`` search asks together and fuses: free or flat-rate ones only, since every call is spent.
    web_merge: List[str] = field(default_factory=lambda: _env_list("V2_WEB_MERGE_ENGINES", "keenable,duckduckgo"))
    news_merge: List[str] = field(default_factory=lambda: _env_list("V2_NEWS_MERGE_ENGINES", "keenable,duckduckgo"))
    academic_merge: List[str] = field(default_factory=lambda: _env_list("V2_ACADEMIC_MERGE_ENGINES",
                                                                        "openalex,semantic_scholar,arxiv"))

    def __post_init__(self) -> None:
        self.llm_enabled = self.llm_enabled and bool(self.gg_url)


_SETTINGS: Optional[V2Settings] = None


def get_settings() -> V2Settings:
    global _SETTINGS
    if _SETTINGS is None:
        _SETTINGS = V2Settings()
    return _SETTINGS


def reset_settings() -> None:
    """Tests change the environment between cases."""
    global _SETTINGS
    _SETTINGS = None


@dataclass
class ClientV2:
    purpose: Optional[str]
    route_queries: bool
    allow_paid_fallback: bool


def client_settings(overrides: Any, client_id: str) -> ClientV2:
    s = get_settings()
    block: Dict[str, Any] = {}
    try:
        block = (overrides.for_client(client_id) or {}).get("v2", {}) or {}
    except Exception:
        block = {}
    return ClientV2(
        purpose=(block.get("purpose") or None),
        route_queries=bool(block.get("route_queries", s.route_queries_default)),
        allow_paid_fallback=bool(block.get("allow_paid_fallback", True)),
    )
