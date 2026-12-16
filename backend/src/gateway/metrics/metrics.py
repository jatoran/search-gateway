from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest

registry = CollectorRegistry()
REQS = Counter(
    "gateway_requests_total",
    "Total requests",
    ["provider", "action", "client_id", "status"],
    registry=registry,
)
CACHE_HITS = Counter(
    "gateway_cache_hits_total",
    "Cache hits",
    ["provider", "action"],
    registry=registry,
)
CACHE_MISSES = Counter(
    "gateway_cache_misses_total",
    "Cache misses",
    ["provider", "action"],
    registry=registry,
)
CACHE_STALE_SERVED = Counter(
    "gateway_cache_stale_served_total",
    "Stale responses served",
    ["provider", "action"],
    registry=registry,
)
COST_USD = Counter(
    "gateway_cost_usd_total",
    "Total estimated cost USD",
    ["provider", "action", "client_id"],
    registry=registry,
)
DUR = Histogram(
    "gateway_request_duration_seconds",
    "Duration seconds",
    ["provider", "action"],
    registry=registry,
)

try:
    from prometheus_client import Gauge

    CIRCUIT_STATE = Gauge(
        "gateway_circuit_state",
        "Circuit state per provider (0=closed,1=open)",
        ["provider"],
        registry=registry,
    )
except Exception:  # pragma: no cover
    CIRCUIT_STATE = None

# Brave tier tracking
BRAVE_TIER_REQS = Counter(
    "gateway_brave_tier_requests_total",
    "Requests per Brave API tier (free or base_ai)",
    ["tier"],
    registry=registry,
)

# Requests that left through the optional proxy/VPN route
PROXY_REQS = Counter(
    "gateway_egress_requests_total",
    "Requests egressed through a proxy/VPN by outcome",
    ["provider", "egress", "outcome"],
    registry=registry,
)
# v2 pipeline: one count per extracted or monitored URL, by outcome and the tier that answered
# (cache hits carry the tier that originally fetched the page), and model spend by purpose.
V2_ITEMS = Counter(
    "gateway_v2_items_total",
    "v2 extract/monitor items by status and answering tier",
    ["action", "status", "tier", "cache"],
    registry=registry,
)
V2_LLM_USD = Counter(
    "gateway_v2_llm_usd_total",
    "v2 decision/chat model spend (LLM gateway estimate)",
    ["purpose"],
    registry=registry,
)
# v2 background jobs: finished jobs by kind and final status, and items still waiting to run.
V2_JOBS = Counter(
    "gateway_v2_jobs_total",
    "v2 background jobs finished, by kind and final status",
    ["kind", "status"],
    registry=registry,
)
V2_JOB_ITEMS_PENDING = Gauge(
    "gateway_v2_job_items_pending",
    "v2 background job items waiting to run",
    registry=registry,
)

